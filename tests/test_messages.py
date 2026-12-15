from fastcs_bacnet.core.messages import MAX_LISTED, limited_list, repeated_message


def test_limited_list_joins_every_item_when_there_are_few():
    assert limited_list(["a", "b", "c"]) == "a; b; c"


def test_limited_list_lists_at_most_max_listed_items():
    items = [str(number) for number in range(MAX_LISTED)]

    assert limited_list(items) == "; ".join(items)


def test_limited_list_counts_the_items_not_listed():
    items = [str(number) for number in range(MAX_LISTED + 3)]

    assert limited_list(items) == "; ".join(items[:MAX_LISTED]) + "; and 3 more"


def test_repeated_message_is_none_when_nothing_is_repeated():
    assert repeated_message("PV name", {"A:B": [2], "A:C": [3]}, "x.csv") is None


def test_repeated_message_lists_each_repeated_value_with_its_rows():
    message = repeated_message(
        "PV name", {"A:B": [2, 5], "A:C": [3], "A:D": [4, 6, 7]}, "x.csv"
    )

    assert message == (
        "2 PV name(s) appear more than once in x.csv: "
        "A:B (rows 2, 5); A:D (rows 4, 6, 7)"
    )


def test_repeated_message_counts_the_repeated_values_not_listed():
    rows_by_value = {f"A:{number}": [1, 2] for number in range(MAX_LISTED + 1)}

    message = repeated_message("PV name", rows_by_value, "x.csv")

    assert message is not None
    assert message.startswith(f"{MAX_LISTED + 1} PV name(s) appear")
    assert message.endswith("; and 1 more")
