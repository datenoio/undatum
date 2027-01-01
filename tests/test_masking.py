"""Tests for data masking utilities."""

import pytest

from undatum.common.masking import (
    hash_value,
    mask_value,
    randomize_string,
    record_masker,
    redact,
)


class TestRedact:
    """Test redact function."""

    def test_redact_string(self):
        """Test redacting a string value."""
        assert redact("sensitive data") == "***"
        assert redact("email@example.com") == "***"

    def test_redact_none(self):
        """Test redacting None value."""
        assert redact(None) == "***"

    def test_redact_custom_token(self):
        """Test redacting with custom token."""
        assert redact("data", token="[REDACTED]") == "[REDACTED]"
        assert redact(None, token="[REDACTED]") == "[REDACTED]"


class TestHashValue:
    """Test hash_value function."""

    def test_hash_value_string(self):
        """Test hashing a string value."""
        result = hash_value("test value")
        assert isinstance(result, str)
        assert len(result) == 16  # First 16 characters of hex digest

    def test_hash_value_none(self):
        """Test hashing None value."""
        assert hash_value(None) == ""

    def test_hash_value_deterministic(self):
        """Test that hashing is deterministic."""
        value = "test value"
        result1 = hash_value(value)
        result2 = hash_value(value)
        assert result1 == result2

    def test_hash_value_with_salt(self):
        """Test hashing with salt."""
        value = "test value"
        result1 = hash_value(value, salt="salt1")
        result2 = hash_value(value, salt="salt2")
        assert result1 != result2

    def test_hash_value_different_values(self):
        """Test that different values produce different hashes."""
        result1 = hash_value("value1")
        result2 = hash_value("value2")
        assert result1 != result2

    def test_hash_value_numeric(self):
        """Test hashing numeric value."""
        result = hash_value(12345)
        assert isinstance(result, str)
        assert len(result) == 16


class TestRandomizeString:
    """Test randomize_string function."""

    def test_randomize_string_basic(self):
        """Test randomizing a string."""
        original = "test string"
        result = randomize_string(original)
        assert isinstance(result, str)
        assert result != original
        # Should preserve approximate length
        assert abs(len(result) - len(original)) <= 2

    def test_randomize_string_none(self):
        """Test randomizing None value."""
        result = randomize_string(None)
        assert isinstance(result, str)
        # None returns empty string
        assert result == ""

    def test_randomize_string_custom_length(self):
        """Test randomizing with custom length."""
        original = "test"
        result = randomize_string(original, length=10)
        assert len(result) == 10

    def test_randomize_string_different_results(self):
        """Test that randomization produces different results."""
        original = "test string"
        result1 = randomize_string(original)
        result2 = randomize_string(original)
        # Results should be different (very high probability)
        assert result1 != result2

    def test_randomize_string_numeric(self):
        """Test randomizing numeric value."""
        result = randomize_string(12345)
        assert isinstance(result, str)


class TestMaskValue:
    """Test mask_value function."""

    def test_mask_value_redact(self):
        """Test masking with redact method."""
        result = mask_value("sensitive", method="redact")
        assert result == "***"

    def test_mask_value_hash(self):
        """Test masking with hash method."""
        result = mask_value("sensitive", method="hash")
        assert isinstance(result, str)
        assert len(result) == 16

    def test_mask_value_hash_with_salt(self):
        """Test masking with hash method and salt."""
        result = mask_value("sensitive", method="hash", salt="mysalt")
        assert isinstance(result, str)
        assert len(result) == 16

    def test_mask_value_randomize(self):
        """Test masking with randomize method."""
        result = mask_value("sensitive", method="randomize")
        assert isinstance(result, str)
        assert result != "sensitive"

    def test_mask_value_default_method(self):
        """Test masking with default method."""
        # mask_value requires method parameter, no default
        # Test with explicit redact
        result = mask_value("sensitive", method="redact")
        assert result == "***"

    def test_mask_value_none(self):
        """Test masking None value."""
        result = mask_value(None, method="redact")
        assert result == "***"

    def test_mask_value_invalid_method(self):
        """Test masking with invalid method."""
        # Should raise ValueError
        with pytest.raises(ValueError, match="Unknown masking method"):
            mask_value("sensitive", method="invalid")


def _flat(record, **kwargs):
    from iterable.helpers.nested import project_row_nested

    return project_row_nested(record, **kwargs)


class TestRecordMasker:
    """A flattened record holds a nested value more than once."""

    RECORD = {
        "id": 1,
        "addr": {"city": "Berlin", "geo": {"lat": 5, "lng": 6}},
        "items": [{"sku": "a1", "tag": {"c": "x9"}}, {"sku": "a2"}],
        "a.b": {"c.d": "deep"},
    }

    @pytest.mark.parametrize(
        ("field", "values", "kept"),
        [
            ("addr.city", ["Berlin"], ["'lat': 5", "a1"]),
            ("addr.geo.lat", ["'lat': 5", "'addr.geo.lat': 5"], ["Berlin", "'lng': 6"]),
            ("addr.geo", ["lat'", "lng'"], ["Berlin"]),
            ("addr", ["Berlin", ": 5", ": 6"], ["a1", "deep"]),
            ("items.sku", ["a1", "a2"], ["x9", "Berlin"]),
            ("items.tag.c", ["x9"], ["a1"]),
            ("items", ["a1", "a2", "x9"], ["Berlin"]),
            ("a.b.c.d", ["deep"], ["Berlin"]),
        ],
    )
    def test_all_copies_are_masked(self, field, values, kept):
        """No copy stays readable, and nothing else changes."""
        masked = record_masker([field], "redact")(_flat(self.RECORD))
        text = str({k: v for k, v in masked.items() if v != "***"})
        assert masked[field] == "***"
        assert not [value for value in values if value in text]
        assert not [value for value in kept if value not in text]

    def test_input_is_not_changed(self):
        """The record and its objects stay as they were."""
        record = _flat(self.RECORD)
        before = repr(record)
        record_masker(["addr.city", "items.sku", "addr"], "redact")(record)
        assert repr(record) == before

    @pytest.mark.parametrize("method", ["hash", "randomize"])
    def test_copies_get_the_same_mask(self, method):
        """A random mask is the same in every copy too."""
        masked = record_masker(["addr.city", "addr.geo.lat"], method)(_flat(self.RECORD))
        assert masked["addr"]["city"] == masked["addr.city"] != "Berlin"
        assert masked["addr"]["geo"]["lat"] == masked["addr.geo.lat"] == masked["addr.geo"]["lat"]

    @pytest.mark.parametrize("fields", [["addr", "addr.city"], ["addr.city", "addr", "addr.city"]])
    def test_object_and_its_field(self, fields):
        """The hash is that of the original value, in any order of the names."""
        masked = record_masker(fields, "hash")(_flat(self.RECORD))
        assert masked["addr.city"] == hash_value("Berlin")
        assert masked["addr"] == hash_value(self.RECORD["addr"])

    def test_list_that_is_not_flattened(self):
        """A list that starts with a scalar stays a list; its objects are masked."""
        masked = record_masker(["items.sku"], "redact")({"items": [1, {"sku": "a3"}], "n": None})
        assert masked == {"items": [1, {"sku": "***"}], "n": None}

    def test_flat_names_with_dots(self):
        """Masking a plain column does not touch others that start with its name."""
        record = {"a": "x", "a.b": "y", "ab": "z"}
        assert record_masker(["a"], "redact")(record) == {"a": "***", "a.b": "y", "ab": "z"}
        assert record_masker(["a.b"], "redact")(record) == {"a": "x", "a.b": "***", "ab": "z"}

    def test_operation(self):
        """The SDK and the agent tools mask the same way."""
        from undatum.ops.query import Mask, MaskConfig

        rows = [_flat(self.RECORD), "not a record"]
        masked = list(Mask().apply(rows, MaskConfig(fields=("addr.city",))))
        assert masked[0]["addr"]["city"] == masked[0]["addr.city"] == "***"
        assert masked[1] == "not a record"
