from copy import deepcopy

import pytest

from gsab import ValidationError, join


def test_inner_preserves_both_orders_and_all_matches():
    left = [{"order": "A", "id": 2}, {"order": "B", "id": 1}, {"order": "C", "id": 2}, {"id": 3}]
    right = [{"id": 2, "item": "x"}, {"id": 1, "item": "y"}, {"id": 2, "item": "z"}]
    assert join(left, right, on="id") == [
        {"order": "A", "id": 2, "item": "x"},
        {"order": "A", "id": 2, "item": "z"},
        {"order": "B", "id": 1, "item": "y"},
        {"order": "C", "id": 2, "item": "x"},
        {"order": "C", "id": 2, "item": "z"},
    ]


def test_left_join_keeps_different_key_names_and_suffixes_only_clashes():
    orders = [{"id": 1, "customer_id": 9, "name": "book"}, {"id": 2, "customer_id": 8}]
    customers = [{"id": 9, "name": "Ada", "city": "London"}]
    before = deepcopy((orders, customers))
    keys = ("customer_id", "id")
    with pytest.raises(ValidationError, match="id, name.*suffix"):
        join(orders, customers, on=keys)
    rows = join(orders, customers, on=keys, how="left", suffix="_customer")
    assert rows == [
        {**orders[0], "id_customer": 9, "name_customer": "Ada", "city": "London"},
        {**orders[1], "id_customer": None, "name_customer": None, "city": None},
    ]
    rows[0]["name"] = "changed"
    assert (orders, customers) == before


def test_missing_values_never_match_and_all_right_fields_are_known():
    left = [{"id": None}, {"id": ""}, {"id": 0}]
    right = [{"id": None, "a": 1}, {"id": "", "b": 2}]
    assert join(left, right, on="id") == []
    assert join(left, right, on=("id", "id"), how="left") == [
        {"id": key, "a": None, "b": None} for key in (None, "", 0)
    ]


def test_matching_requires_same_type_and_value_including_falsy_keys():
    left = [{"id": key} for key in ("1", 1, 0, False)]
    right = [{"id": key} for key in (True, 1.0, 0, False)]
    assert join(left, right, on="id") == [{"id": 0}, {"id": False}]
    assert join([{"id": "1"}], [{"id": 1}], on="id") == []


def test_empty_right_has_no_fields_to_add():
    left = [{"id": 1}]
    assert join([], left, on="id", how="left") == []
    assert join(left, [], on="id") == []
    result = join(left, [], on="id", how="left")
    assert result == left
    assert result[0] is not left[0]


@pytest.mark.parametrize("side", ["left", "right"])
def test_suffix_cannot_overwrite_an_existing_field_on_either_side(side):
    left, right = [{"id": 1, "x": 2}], [{"id": 1, "x": 3}]
    (left if side == "left" else right).append({"id": 2, "x_r": 4})
    with pytest.raises(ValidationError, match="x_r.*suffix"):
        join(left, right, on="id", suffix="_r")


@pytest.mark.parametrize("side", ["left", "right"])
@pytest.mark.parametrize("bad", [{}, {"id": []}, {"id": {"data": 1}}])
def test_validate_each_key_even_when_other_side_is_empty(side, bad):
    rows = [{"id": 1}, bad]
    left, right = (rows, []) if side == "left" else ([], rows)
    reason = "Unhashable" if bad else "Missing"
    with pytest.raises(ValidationError, match=f"{reason} {side}.*id"):
        join(left, right, on="id")


@pytest.mark.parametrize("on", [None, ("id",), ("id", "a", "b"), ("id", 1)])
def test_invalid_key_spec(on):
    with pytest.raises(ValidationError, match="on"):
        join([], [], on=on)


def test_invalid_options():
    with pytest.raises(ValidationError, match="how"):
        join([], [], on="id", how="outer")
    with pytest.raises(ValidationError, match="suffix"):
        join([], [], on="id", suffix=2)
