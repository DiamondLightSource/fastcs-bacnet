[![CI](https://github.com/DiamondLightSource/fastcs-bacnet/actions/workflows/ci.yml/badge.svg)](https://github.com/DiamondLightSource/fastcs-bacnet/actions/workflows/ci.yml)
[![Coverage](https://codecov.io/gh/DiamondLightSource/fastcs-bacnet/branch/main/graph/badge.svg)](https://codecov.io/gh/DiamondLightSource/fastcs-bacnet)
[![PyPI](https://img.shields.io/pypi/v/fastcs-bacnet.svg)](https://pypi.org/project/fastcs-bacnet)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](https://www.apache.org/licenses/LICENSE-2.0)

# fastcs-bacnet

Serves the BACnet objects of Diamond's Building Management System (BMS) as EPICS
Channel Access PVs, using [FastCS](https://github.com/DiamondLightSource/FastCS).

The IOC subscribes to each object with a BACnet change of value (CoV) subscription,
rather than polling, so it adds as little traffic to the BMS network as possible.
Each update the device sends is written straight to the object's PV. The IOC also
generates Phoebus screens for every PV, and serves statistics PVs that show which
devices and objects are responding.

What            | Where
:---:           | :---:
Source          | <https://github.com/DiamondLightSource/fastcs-bacnet>
PyPI            | `pip install fastcs-bacnet`
Container       | `ghcr.io/diamondlightsource/fastcs-bacnet:<version>`
Releases        | <https://github.com/DiamondLightSource/fastcs-bacnet/releases>

## How it is used

The system runs in two phases, as two subcommands of `fastcs-bacnet`:

1. **`generate`**, run by hand whenever IFM deliver an EDE file of new BACnet
   devices and objects. It names a PV for each new object, adds them to the
   **mapping file** of every object served, and reports them so the names can be
   checked before they are served.
2. **`serve`**, run in Kubernetes, which runs the IOC from the mapping file and
   the Device to IP mapping file alone.

```
  EDE file from IFM ─┬──▶ fastcs-bacnet generate ──▶ mapping file ──┐
  Device to IP map ──┘     (by hand, with bms.ini)   (+ BMS.grp)    │
                                                                    ▼
                         Device to IP map ──▶ fastcs-bacnet serve ──▶ PVs + screens
                                                  (Kubernetes)
```

Doing all the naming by hand first means any problem with a new PV name is found
by a person running `generate`, not by the IOC failing to start in Kubernetes.

## The files

### EDE file (input to `generate`, from IFM)

An Excel workbook with a sheet named `EDE`, listing **only the new** BACnet objects,
one per row. The row of column headings starts with `# keyname`, and the columns
are found by their headings, so their order does not matter. These columns are
used:

Heading               | Meaning
---                   | ---
`device-obj-instance` | The BACnet device instance of the object's device
`object-name`         | The object's BACnet name, from which its PV name is made
`object-type`         | The BACnet object type code (see below)
`object-instance`     | The object's instance on its device
`description`         | The object's description (optional)

Only analog and binary objects are supported: object types 0 to 5
(analog-input, analog-output, analog-value, binary-input, binary-output and
binary-value). Blank rows, and rows starting with `#`, are skipped.

[`examples/gizmo_EDE.xlsx`](examples/gizmo_EDE.xlsx)
is an example, for the test "gizmo" device on the controls development network.

### Device to IP mapping file (input to both commands)

A CSV file giving the IPv4 address of every BACnet device, with these columns,
which must all be present:

Column        | Meaning
---           | ---
`device`      | The device's BACnet device instance
`ip`          | The device's IPv4 address
`description` | The device's description, which may be blank. `generate` gives it to the objects of a device new to the mapping file; `serve` does not use it

For example:

```csv
device,ip,description
2098177,172.23.240.101,
16863,192.168.6.3,DEB MCCP03 AHU Plantroom
```

Every device in the mapping file and the EDE file must be listed. A device may
only be listed once, and an IP address may only be given to one device. Devices
are reached on the standard BACnet port, 47808.

[`examples/device_ip_mapping.csv`](examples/device_ip_mapping.csv)
is an example.

### `bms.ini` (built into `generate`)

The BMS configuration file that `dls_bms` (the `src/dls_bms` git submodule) uses to
make a DLS-style PV name from each object's BACnet name and device. `generate`
always uses the copy in the submodule, `src/dls_bms/tests/bms.ini`, which is
installed with fastcs-bacnet. To change it, for example to add a new device, update
the file in `dls_bms` and move the submodule to that commit.

### Mapping file (written by `generate`, input to `serve`)

The list of every object served and the PV it is served as. It is in the format of
the BMS to EPICS mapping file supplied to IFM, which tells them which PV is which
BMS point, and may be either a `.csv` file or an `.xlsx` workbook (with a sheet
named `epics-bars-output`). Its columns are:

```csv
Device,Device description,Type,Instance,Object BACnet name,Object description,EPICS name
2098177,,0,6,DH'GF'Giz'AI6,,SV-BM-EHAHU-10:GF:GIZ:AI6
2098177,,1,4,DH'GF'Giz'AO4,,SV-BM-EHAHU-10:GF:GIZ:AO4
2098177,,4,3,DH'GF'Giz'BO3,,SV-BM-EHAHU-10:GF:GIZ:BO3
```

`serve` gives each PV's `DESC` field its object's BACnet name, as the legacy BMS
IOC did, so a PV can be traced to its BMS point. Channel Access clients see at
most 39 characters of a `DESC`, so a longer name is shortened from the front, a
part at a time (`serve` logs how many are): for example
`Synchrotron'Beamlines'IO6LLab'Ahu'char_lin_1(Out)` becomes
`Beamlines'IO6LLab'Ahu'char_lin_1(Out)`. The file keeps the whole name.

`generate` updates it in place, so the same file is the input next time IFM send
new objects. To change an object already in it, such as to rename its PV, edit the
file by hand.

## `generate`: adding new objects from IFM

```
fastcs-bacnet generate MAPPING IP_MAPPING EDE_FILE [--archiver-out PATH] [--ioc-name NAME] [--log-level LEVEL]
```

For example, to add the gizmo's objects to `local/gizmo_mapping.csv` (in a
clone of this repository, git ignores `local/`, which is for files like these
that are never committed):

```console
$ fastcs-bacnet generate local/gizmo_mapping.csv \
    examples/device_ip_mapping.csv \
    examples/gizmo_EDE.xlsx \
    --archiver-out local/BMS.grp
W Mapping file local/gizmo_mapping.csv does not exist, so starting a new one
I Wrote Archiver group of 12 PVs to local/BMS.grp
I Added 3 new object(s) to local/gizmo_mapping.csv, which had 0, including 1 new device(s): 2098177
I New PV SV-BM-EHAHU-10:GF:GIZ:AI6 for device 2098177 object 0:6 (DH'GF'Giz'AI6)
I New PV SV-BM-EHAHU-10:GF:GIZ:AO4 for device 2098177 object 1:4 (DH'GF'Giz'AO4)
I New PV SV-BM-EHAHU-10:GF:GIZ:BO3 for device 2098177 object 4:3 (DH'GF'Giz'BO3)
```

(Log lines are shortened here: each also has a timestamp and the source of the
message.)

`generate`:

1. reads the mapping file, if it exists, or starts a new one;
2. reads the EDE file, and names a PV for each new object from `bms.ini`. A new
   object on a device already in the mapping file is given that device's
   description, and one on a new device the description in the Device to IP
   mapping file, if it has one;
3. checks everything below, and only if every check passes, writes the mapping
   file back with the new objects added, sorted by device and object;
4. with `--archiver-out`, also writes the EPICS Archiver group file (e.g.
   `BMS.grp`), archiving the PV of **every** object in the mapping file, and
   then some of the IOC's [statistics PVs](#serve-running-the-ioc), named after
   `--ioc-name` (see [Archived statistics PVs](#archived-statistics-pvs) below);
5. logs each new object and its PV name, for you to check.

It stops, writing nothing, if:

- an object in the EDE file is already in the mapping file. IFM's EDE files should
  only list new objects, so a known one is a mistake; to change an existing object,
  edit the mapping file by hand;
- a new PV name is given to more than one object, or is already in the mapping file;
- a device in either file has no IP address in the Device to IP mapping file;
- a PV name could not be served (see [PV names](#pv-names) below), or is under
  the IOC's name, `--ioc-name`, which its statistics PVs are served under.

Give `generate` the same `--ioc-name` as `serve`; both default to
`SV-BM-SERV-02`.

### Archived statistics PVs

As well as each object's PV, the Archiver group file archives these statistics
PVs, which show how many subscriptions and devices are working over time:

- `<ioc-name>:STATS:` `TotalSubscriptions`, `ActiveSubscriptions`,
  `InactiveSubscriptions`, `TotalDevices`, `CountActiveDevices`,
  `CountInactiveDevices`, `RunningTasks` and `UndecodablePackets`;
- `<ioc-name>:STATS:Device:<device instance>:CountNotResponding`, for every device
  in the mapping file.

Each is archived on change (`Monitor`) with a period of 5 s, as the IOC only
updates them every 5 s. The others are not archived, as they change every 5 s
(`SecondsSinceContact`) or on every update from a device (`LastContact`), or
repeat what these show (`ActiveDevices`, `InactiveDevices`, `NotResponding`).


## `serve`: running the IOC

```
fastcs-bacnet serve MAPPING IP_MAPPING DEVICE_ID [--bacnet-network NETWORK] [--ca-network NETWORK] [--screens-dir DIR] [--ioc-name NAME] [--log-level LEVEL]
```

For example, to serve the gizmo's objects, letting BAC0 pick the IOC's device ID:

```console
$ fastcs-bacnet serve local/gizmo_mapping.csv examples/device_ip_mapping.csv \
    random --screens-dir local/screens
```

Option             | Default         | Meaning
---                | ---             | ---
`--bacnet-network` | default route   | The BACnet network, e.g. `192.168.0.0/16`. BACnet is sent and received on this machine's address in it, which must be its only one there
`--ca-network`     | every network   | The network to serve Channel Access on, e.g. `172.23.240.0/20`. The IOC sends nothing on any other (see below)
`--screens-dir`    | `./screens`     | Where to write the Phoebus screens. Open `index.bob` in it.
`--ioc-name`       | `SV-BM-SERV-02` | The prefix of the IOC's statistics PVs. Use the same name as for `generate`
`--log-level`      | `INFO`          | One of `TRACE`, `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`

`DEVICE_ID` is the IOC's own BACnet device ID. It has no default, so a
production IOC never runs with an ID nobody chose. It is one of:

- a number from 1 to 4194302, the device ID allocated to the IOC on the BMS
  network. 0 is not allowed, as BAC0 would take it as no ID given and pick a
  random one;
- `from-ip`, to make it from the IOC's address in `--bacnet-network`, which it
  needs, by IFM's rule: the last digit of the second and third octets, then all
  of the fourth. So 192.168.4.243 is 84243. This is for Kubernetes, where the
  IOC can run on any node, and each node's address has its own ID. Every third
  octet assigned on the BMS network is less than 10, so an address with a higher
  one is logged as an error, as its ID may be another address's, but the IOC
  still runs;
- `random`, BAC0's choice between 3056177 and 3057176, which changes every time
  the IOC starts. This is only for testing.

Without `--bacnet-network`, BAC0 uses the address of the route to the internet
(the default route). Give it when that is not on the BMS network, as on the
Kubernetes nodes: in a pod with host networking, the IOC then uses its node's
address on the BMS network. For example, on the Controls Development Network
(172.23.240.0/20), which carries both BACnet and Channel Access:

```console
$ fastcs-bacnet serve bms_mapping.csv device_ip_mapping.csv from-ip \
    --bacnet-network 172.23.240.0/20 --ca-network 172.23.240.0/20
```

The IOC logs the device ID and address it runs as, e.g.
`BACnet device ID 35103 at 172.23.245.103:47808`. Here it first logs the error
for the third octet, 245, being over 9. This can be ignored on the Controls Dev network.

By default the IOC's Channel Access server listens on every network, and
broadcasts its beacons on each. The BMS network must carry nothing but BACnet,
so in Kubernetes give `--ca-network`, the primary network. The IOC then finds
its address there (which must be its only one) and sets these EPICS environment
variables for its Channel Access server, replacing (with a warning) any set
differently:

Variable                          | Set to
---                               | ---
`EPICS_CAS_INTF_ADDR_LIST`        | its address, the only one it listens on. It also listens on the network's broadcast address, so clients can still find its PVs by broadcast
`EPICS_CAS_AUTO_BEACON_ADDR_LIST` | `NO`
`EPICS_CAS_BEACON_ADDR_LIST`      | the network's broadcast address, the only one its beacons are sent to

It logs them, e.g. `Serving Channel Access only on 172.23.245.103, with beacons
to 172.23.255.255`.

The IOC starts a BACnet client on the machine's network interface and subscribes
to every object. Devices are started together, but each device is only sent one
subscription request at a time. It serves:

- **one PV per object**, named in the mapping file, whose value is the object's
  present value: a float for analog objects, a boolean for binary ones. The value
  updates whenever the device sends a change of value;
- **statistics PVs** under `<ioc-name>:STATS:`, for example:
  - `ActiveSubscriptions`, `InactiveSubscriptions` and `TotalSubscriptions`;
  - `TotalDevices`, `CountActiveDevices`, `CountInactiveDevices`, and the lists
    `ActiveDevices` and `InactiveDevices`. A device is active if any of its
    subscriptions is;
  - `RunningTasks`, the number of asyncio tasks in the IOC;
  - `UndecodablePackets`, how many BACnet packets received since the IOC started
    could not be decoded, so were ignored. The log has a warning for the first
    from each sender, with its contents, and then at most one an hour, with a
    count. Each names the device that sent them, with its description, from the
    Device to IP mapping file, or says the sender is not in that file, so is
    not a device the IOC serves. Unconfirmed private transfers are not counted,
    and only logged at debug level: their contents are defined by each vendor,
    and are never meant for the IOC (the Siemens PXC controllers each broadcast
    one regularly that cannot be decoded);
  - for each device, under `Device:<device instance>:`, `LastContact`,
    `SecondsSinceContact`, `CountNotResponding` and `NotResponding` (which objects
    are not sending updates, and why).

It also starts an interactive shell, which is useful for debugging.

### Keeping subscriptions alive

Subscriptions last an hour, and are renewed before they expire. When a device
cannot be reached, the rest of its subscriptions wait until it is heard from again,
rather than each timing out. When a device sends an I-Am, as it does when it
restarts, its subscriptions are renewed, so a restarted device starts sending
updates again without restarting the IOC. The log shows
`Handling I-Am from device <ip>:47808` when that happens; run with
`--log-level DEBUG` to see every I-Am received.

Change of value notifications are not acknowledged, so a device that has gone
quiet does not make its subscriptions inactive until the next renewal fails. Use
the `SecondsSinceContact` PV to see how long it is since a device was last heard
from. A device whose values have not changed is also quiet, so this alone does not
show the device is down.

### PV names

FastCS builds the IOC and its screens from the parts of each PV name between
colons, and cannot serve every name as it is. A part that is not made of
capitalised words (for example `02`, `1F1` or `DAY-OUT`), or a name that is also
the start of another PV name (`A:B` alongside `A:B:C`), is served under a
generated name made from the object's type and instance, such as
`SV-BM-CH1-01:AI7484`. The name in the mapping file is then served as an **alias**
of that PV, so both names work; the screens show the generated name.

`generate` and `serve` both check that every name can be served this way.

### Network access

The IOC needs:

- to reach every device on UDP port 47808, and receive their replies and
  notifications on the same port;
- to serve Channel Access to its clients. To try it on a machine where another IOC
  already serves the same PV names, set `EPICS_CAS_INTF_ADDR_LIST=127.0.0.1` so
  its PVs are only seen on that machine.

## Running in a container

Each release is published as a container image whose entry point is
`fastcs-bacnet`:

```console
$ docker run --rm --network host \
    -v $PWD:/data \
    ghcr.io/diamondlightsource/fastcs-bacnet:<version> \
    serve /data/local/gizmo_mapping.csv /data/examples/device_ip_mapping.csv random \
    --screens-dir /data/local/screens
```

In Kubernetes it runs from the `bms-services` repository's `bms-ioc` service, with
the screens written to `/epics/opi`, where the `bms-epics-opis` service serves
them to Phoebus over HTTP. The Device to IP mapping file is in the service's
`config/` directory, mounted at `/epics/ioc/config`. A `config/` directory
becomes a Kubernetes ConfigMap, which is limited to 1 MiB, too small for the
mapping file of the whole BMS, so the mapping file is in the service's
`mapping/` directory instead. Before the IOC starts, an init container clones
`bms-services` (only the files it needs), checks out the commit Argo CD
deployed, and copies the mapping file to a volume the IOC reads at
`/epics/ioc/mapping`. The service's `rebootEveryCommit` setting gives the init
container that commit, and restarts the IOC on every commit to `bms-services`,
so the IOC always serves the mapping file committed with its configuration.

## Creating the first files from the BMS XML export

`bms-xml-convert` makes an EDE file and a Device to IP mapping file from the BMS's
XML export (such as `dls-last-saved.xml`), for starting a mapping file from the
whole BMS. The Device to IP mapping file includes each device's description, so
`generate` fills in the mapping file's `Device description` column:

```console
$ bms-xml-convert dls-last-saved.xml --ede full_EDE.xlsx --ip-mapping ip_map.csv
$ fastcs-bacnet generate BMS-EPICS.xlsx ip_map.csv full_EDE.xlsx
```

## Development

The repository includes `dls_bms` as a git submodule, so clone it with:

```console
$ git clone --recurse-submodules https://github.com/DiamondLightSource/fastcs-bacnet.git
```

or, in an existing clone, run `git submodule update --init`.

Then, with [uv](https://docs.astral.sh/uv/):

```console
$ uv sync              # create the virtual environment
$ uv run tox -p        # run pre-commit, pyright and the tests
$ uv run pytest        # or just the tests
```

The repository also has a VS Code dev container in `.devcontainer/`.

The tests run dummy BACnet devices on the local machine, so they need no BMS
network.

### Running the IOC against a dummy device

`tests/dummy_device.py` can also run a dummy BACnet device to try the IOC
against, with no BMS network. It is device 456 at 127.0.0.2, with three objects
whose values change every 5 seconds, so the IOC receives CoV updates:

```console
$ uv run python -m tests.dummy_device
```

The IOC and the device both need BACnet's port, 47808, so the device is at
127.0.0.2 and the IOC at 127.0.0.1. Both are this machine on Linux, where all of
127.0.0.0/8 is the loopback interface. In another terminal, make a Device to IP
mapping file, `local/dummy_ip_map.csv`:

```csv
device,ip,description
456,127.0.0.2,Dummy device
```

and a mapping file, `local/dummy_mapping.csv`:

```csv
Device,Device description,Type,Instance,Object BACnet name,Object description,EPICS name
456,Dummy device,0,0,Temperature,,DUMMY:Temperature
456,Dummy device,2,1,Setpoint,,DUMMY:Setpoint
456,Dummy device,3,2,Running,,DUMMY:Running
```

Then serve them, with BACnet and Channel Access both on 127.0.0.1:

```console
$ uv run fastcs-bacnet serve local/dummy_mapping.csv local/dummy_ip_map.csv 1234 \
    --bacnet-network 127.0.0.0/8 --ca-network 127.0.0.0/8 --screens-dir local/screens
```

and, in a third terminal, read the PVs, which change every 5 seconds:

```console
$ export EPICS_CA_ADDR_LIST=127.0.0.1 EPICS_CA_AUTO_ADDR_LIST=NO
$ camonitor DUMMY:Temperature DUMMY:Setpoint DUMMY:Running
```

Releases are made by pushing a git tag, which builds and publishes the container
image.
