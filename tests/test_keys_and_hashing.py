from datetime import datetime, timezone, timedelta
import pytest
from fares_scraper.base.types.common import OneWayFare


def test_flight_key_encoding_and_types():
    """
    Verify OneWayFare(...).flight_key and .fare_key return int (signed 64-bit) without TypeError.
    """
    fare = OneWayFare(
        origin="MXP",
        destination="BCN",
        dep_time=datetime(2026, 6, 15, 10, 30),
        arr_time=datetime(2026, 6, 15, 12, 30),
        fare=49.99,
        currency="EUR",
        operating_carrier="FR",
        operating_flight_number=1234,
    )

    flight_key = fare.flight_key
    fare_key = fare.fare_key

    assert isinstance(flight_key, int), f"flight_key is not an int: {type(flight_key)}"
    assert type(flight_key) is int
    assert not isinstance(flight_key, bool)

    assert isinstance(fare_key, int), f"fare_key is not an int: {type(fare_key)}"
    assert type(fare_key) is int
    assert not isinstance(fare_key, bool)


def test_signed_int64_bounds():
    """
    Verify keys are strictly within [-2**63, 2**63 - 1].
    """
    min_int64 = -2**63
    max_int64 = 2**63 - 1

    sample_fares = [
        ("FR", 1234, "MXP", "BCN", datetime(2026, 6, 15, 10, 30)),
        ("W6", 100, "BUD", "LTN", datetime(2026, 1, 1, 0, 0)),
        ("U2", 9999, "LGW", "CDG", datetime(2026, 12, 31, 23, 59)),
        ("AZ", 1, "FCO", "JFK", datetime(2026, 7, 20, 15, 45, tzinfo=timezone.utc)),
        ("LH", 500, "FRA", "HND", datetime(2026, 8, 10, 8, 15, tzinfo=timezone(timedelta(hours=9)))),
    ]

    for carrier, flight_no, orig, dest, dep in sample_fares:
        fare = OneWayFare(
            dep_time=dep,
            arr_time=dep + timedelta(hours=2),
            origin=orig,
            destination=dest,
            fare=99.0,
            currency="EUR",
            operating_carrier=carrier,
            operating_flight_number=flight_no,
        )
        assert min_int64 <= fare.flight_key <= max_int64, (
            f"flight_key {fare.flight_key} out of signed int64 bounds [{min_int64}, {max_int64}]"
        )
        assert min_int64 <= fare.fare_key <= max_int64, (
            f"fare_key {fare.fare_key} out of signed int64 bounds [{min_int64}, {max_int64}]"
        )

    # Test a larger sample to ensure both positive and negative signed int64 values are generated
    found_negative = False
    found_positive = False
    for i in range(1, 100):
        fare = OneWayFare(
            dep_time=datetime(2026, 6, 15, 10, 30),
            arr_time=datetime(2026, 6, 15, 12, 30),
            origin="MXP",
            destination="BCN",
            fare=50.0,
            currency="EUR",
            operating_carrier="FR",
            operating_flight_number=i,
        )
        assert min_int64 <= fare.flight_key <= max_int64
        assert min_int64 <= fare.fare_key <= max_int64
        if fare.flight_key < 0:
            found_negative = True
        if fare.flight_key > 0:
            found_positive = True

    assert found_negative, "Expected at least one negative signed int64 key from xxhash wraparound"
    assert found_positive, "Expected at least one positive signed int64 key from xxhash"


def test_delimiter_collision_prevention():
    """
    Verify W6+100 and W+6100 produce different flight_key values.
    """
    dep = datetime(2026, 6, 15, 10, 30)
    arr = datetime(2026, 6, 15, 12, 30)

    fare_w6_100 = OneWayFare(
        dep_time=dep,
        arr_time=arr,
        origin="MXP",
        destination="BCN",
        fare=50.0,
        currency="EUR",
        operating_carrier="W6",
        operating_flight_number=100,
    )
    fare_w_6100 = OneWayFare(
        dep_time=dep,
        arr_time=arr,
        origin="MXP",
        destination="BCN",
        fare=50.0,
        currency="EUR",
        operating_carrier="W",
        operating_flight_number=6100,
    )

    assert fare_w6_100.flight_key != fare_w_6100.flight_key, (
        f"Delimiter collision: W6+100 and W+6100 have identical flight_key: {fare_w6_100.flight_key}"
    )
    assert fare_w6_100.fare_key != fare_w_6100.fare_key, (
        f"Delimiter collision: W6+100 and W+6100 have identical fare_key: {fare_w6_100.fare_key}"
    )


def test_route_sensitivity():
    """
    Verify identical flight number and time with different origin or destination produce
    different flight_key and fare_key values (e.g. MXP-BCN vs MXP-FCO).
    """
    dep = datetime(2026, 6, 15, 10, 30)
    arr = datetime(2026, 6, 15, 12, 30)

    fare_mxp_bcn = OneWayFare(
        dep_time=dep,
        arr_time=arr,
        origin="MXP",
        destination="BCN",
        fare=50.0,
        currency="EUR",
        operating_carrier="FR",
        operating_flight_number=1234,
    )
    fare_mxp_fco = OneWayFare(
        dep_time=dep,
        arr_time=arr,
        origin="MXP",
        destination="FCO",
        fare=50.0,
        currency="EUR",
        operating_carrier="FR",
        operating_flight_number=1234,
    )
    fare_bgy_bcn = OneWayFare(
        dep_time=dep,
        arr_time=arr,
        origin="BGY",
        destination="BCN",
        fare=50.0,
        currency="EUR",
        operating_carrier="FR",
        operating_flight_number=1234,
    )
    fare_bcn_mxp = OneWayFare(
        dep_time=dep,
        arr_time=arr,
        origin="BCN",
        destination="MXP",
        fare=50.0,
        currency="EUR",
        operating_carrier="FR",
        operating_flight_number=1234,
    )

    # Different destination
    assert fare_mxp_bcn.flight_key != fare_mxp_fco.flight_key
    assert fare_mxp_bcn.fare_key != fare_mxp_fco.fare_key

    # Different origin
    assert fare_mxp_bcn.flight_key != fare_bgy_bcn.flight_key
    assert fare_mxp_bcn.fare_key != fare_bgy_bcn.fare_key

    # Reversed route
    assert fare_mxp_bcn.flight_key != fare_bcn_mxp.flight_key
    assert fare_mxp_bcn.fare_key != fare_bcn_mxp.fare_key


def test_datetime_normalization():
    """
    Verify naive vs timezone-aware datetimes (with UTC/offsets) and microseconds formatting
    do not cause false differences.
    """
    # 1. Microseconds in naive datetimes should not cause false differences
    dt_naive_no_micro = datetime(2026, 6, 15, 10, 30, 0, 0)
    dt_naive_with_micro = datetime(2026, 6, 15, 10, 30, 0, 999999)

    fare_naive_1 = OneWayFare(
        dep_time=dt_naive_no_micro,
        arr_time=dt_naive_no_micro + timedelta(hours=2),
        origin="MXP",
        destination="BCN",
        fare=50.0,
        currency="EUR",
        operating_carrier="FR",
        operating_flight_number=1234,
    )
    fare_naive_2 = OneWayFare(
        dep_time=dt_naive_with_micro,
        arr_time=dt_naive_with_micro + timedelta(hours=2),
        origin="MXP",
        destination="BCN",
        fare=50.0,
        currency="EUR",
        operating_carrier="FR",
        operating_flight_number=1234,
    )

    assert fare_naive_1.flight_key == fare_naive_2.flight_key, (
        "Microseconds difference caused differing flight_key for naive datetimes"
    )
    assert fare_naive_1.fare_key == fare_naive_2.fare_key, (
        "Microseconds difference caused differing fare_key for naive datetimes"
    )

    # 2. Timezone-aware datetimes across different UTC offsets representing the same instant
    dt_utc = datetime(2026, 6, 15, 10, 30, 0, tzinfo=timezone.utc)
    dt_plus2 = datetime(2026, 6, 15, 12, 30, 0, tzinfo=timezone(timedelta(hours=2)))
    dt_minus5 = datetime(2026, 6, 15, 5, 30, 0, tzinfo=timezone(timedelta(hours=-5)))

    fare_utc = OneWayFare(
        dep_time=dt_utc,
        arr_time=dt_utc + timedelta(hours=2),
        origin="MXP",
        destination="BCN",
        fare=50.0,
        currency="EUR",
        operating_carrier="FR",
        operating_flight_number=1234,
    )
    fare_plus2 = OneWayFare(
        dep_time=dt_plus2,
        arr_time=dt_plus2 + timedelta(hours=2),
        origin="MXP",
        destination="BCN",
        fare=50.0,
        currency="EUR",
        operating_carrier="FR",
        operating_flight_number=1234,
    )
    fare_minus5 = OneWayFare(
        dep_time=dt_minus5,
        arr_time=dt_minus5 + timedelta(hours=2),
        origin="MXP",
        destination="BCN",
        fare=50.0,
        currency="EUR",
        operating_carrier="FR",
        operating_flight_number=1234,
    )

    assert fare_utc.flight_key == fare_plus2.flight_key == fare_minus5.flight_key, (
        "Timezone offset normalization failed for flight_key"
    )
    assert fare_utc.fare_key == fare_plus2.fare_key == fare_minus5.fare_key, (
        "Timezone offset normalization failed for fare_key"
    )

    # 3. Microseconds in timezone-aware datetimes should not cause false differences
    dt_utc_micro = datetime(2026, 6, 15, 10, 30, 0, 123456, tzinfo=timezone.utc)
    fare_utc_micro = OneWayFare(
        dep_time=dt_utc_micro,
        arr_time=dt_utc_micro + timedelta(hours=2),
        origin="MXP",
        destination="BCN",
        fare=50.0,
        currency="EUR",
        operating_carrier="FR",
        operating_flight_number=1234,
    )

    assert fare_utc.flight_key == fare_utc_micro.flight_key, (
        "Microseconds difference in timezone-aware datetime caused differing flight_key"
    )
    assert fare_utc.fare_key == fare_utc_micro.fare_key, (
        "Microseconds difference in timezone-aware datetime caused differing fare_key"
    )


def test_case_insensitivity():
    """
    Verify lowercase carrier (fr) and origin/destination (mxp, bcn) produce identical
    keys to uppercase (FR, MXP, BCN).
    """
    dep = datetime(2026, 6, 15, 10, 30)
    arr = datetime(2026, 6, 15, 12, 30)

    fare_upper = OneWayFare(
        dep_time=dep,
        arr_time=arr,
        origin="MXP",
        destination="BCN",
        fare=50.0,
        currency="EUR",
        operating_carrier="FR",
        operating_flight_number=1234,
        marketing_carrier="FR",
        marketing_flight_number=1234,
    )
    fare_lower = OneWayFare(
        dep_time=dep,
        arr_time=arr,
        origin="mxp",
        destination="bcn",
        fare=50.0,
        currency="EUR",
        operating_carrier="fr",
        operating_flight_number=1234,
        marketing_carrier="fr",
        marketing_flight_number=1234,
    )
    fare_mixed = OneWayFare(
        dep_time=dep,
        arr_time=arr,
        origin="MxP",
        destination="Bcn",
        fare=50.0,
        currency="EUR",
        operating_carrier="Fr",
        operating_flight_number=1234,
        marketing_carrier="Fr",
        marketing_flight_number=1234,
    )

    assert fare_upper.flight_key == fare_lower.flight_key == fare_mixed.flight_key, (
        f"Case insensitivity failed for flight_key: upper={fare_upper.flight_key}, "
        f"lower={fare_lower.flight_key}, mixed={fare_mixed.flight_key}"
    )
    assert fare_upper.fare_key == fare_lower.fare_key == fare_mixed.fare_key, (
        f"Case insensitivity failed for fare_key: upper={fare_upper.fare_key}, "
        f"lower={fare_lower.fare_key}, mixed={fare_mixed.fare_key}"
    )


def test_codeshare_differentiates_fare_key():
    """
    Verify identical operating flight has same flight_key, but differing marketing carriers
    produce different fare_key.
    """
    dep = datetime(2026, 6, 15, 10, 30)
    arr = datetime(2026, 6, 15, 12, 30)

    operating_fare = OneWayFare(
        dep_time=dep,
        arr_time=arr,
        origin="FRA",
        destination="JFK",
        fare=500.0,
        currency="EUR",
        operating_carrier="LH",
        operating_flight_number=400,
        marketing_carrier="LH",
        marketing_flight_number=400,
    )
    codeshare_fare = OneWayFare(
        dep_time=dep,
        arr_time=arr,
        origin="FRA",
        destination="JFK",
        fare=550.0,
        currency="USD",
        operating_carrier="LH",
        operating_flight_number=400,
        marketing_carrier="UA",
        marketing_flight_number=8840,
    )

    # Identical operating flight must produce identical flight_key
    assert operating_fare.flight_key == codeshare_fare.flight_key, (
        f"Codeshare operating flights have different flight_key: "
        f"{operating_fare.flight_key} != {codeshare_fare.flight_key}"
    )

    # Differing marketing carrier / flight number must produce different fare_key
    assert operating_fare.fare_key != codeshare_fare.fare_key, (
        f"Differing marketing carriers produced identical fare_key: {operating_fare.fare_key}"
    )
