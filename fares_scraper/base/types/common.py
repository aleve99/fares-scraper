from pydantic import BaseModel, computed_field, model_validator
from typing import Optional, List, Any
from datetime import datetime, timezone
import xxhash

def _normalize_dep_time(dt: datetime) -> str:
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return dt.strftime("%Y-%m-%dT%H:%M:%S")

class Airport(BaseModel):
    iata_code: str
    lat: Optional[float] = None
    lng: Optional[float] = None
    name: Optional[str] = None

class OneWayFare(BaseModel):
    dep_time: datetime
    arr_time: datetime
    origin: str
    destination: str
    fare: float
    currency: str
    left: int = -1
    operating_flight_number: int = 0
    marketing_flight_number: int = 0
    operating_carrier: str = ""
    marketing_carrier: str = ""

    @model_validator(mode="after")
    def _backfill_marketing_from_operating(self) -> "OneWayFare":
        if not self.operating_carrier or not self.operating_flight_number:
            raise ValueError(
                f"Operating carrier/flight number missing for "
                f"{self.origin}-{self.destination} at {self.dep_time}"
            )
        if not self.marketing_carrier:
            self.marketing_carrier = self.operating_carrier
        if not self.marketing_flight_number:
            self.marketing_flight_number = self.operating_flight_number
        return self

    @computed_field
    @property
    def flight_key(self) -> int:
        """
        Automatically generated unique identifier for the flight.
        Format: "{origin}|{destination}|{operating_carrier}|{operating_flight_number}|{departure_time}"
        """
        dep_str = _normalize_dep_time(self.dep_time)
        text = f"{self.origin.upper()}|{self.destination.upper()}|{self.operating_carrier.upper()}|{self.operating_flight_number}|{dep_str}"
        unsigned = xxhash.xxh64(text.encode("utf-8")).intdigest()
        return unsigned if unsigned < 2**63 else unsigned - 2**64

    @computed_field
    @property
    def fare_key(self) -> int:
        """
        Automatically generated unique identifier for the specific fare.
        Format: "{origin}|{destination}|{marketing_carrier}|{marketing_flight_number}|{operating_carrier}|{operating_flight_number}|{departure_time}"
        """
        dep_str = _normalize_dep_time(self.dep_time)
        text = f"{self.origin.upper()}|{self.destination.upper()}|{self.marketing_carrier.upper()}|{self.marketing_flight_number}|{self.operating_carrier.upper()}|{self.operating_flight_number}|{dep_str}"
        unsigned = xxhash.xxh64(text.encode("utf-8")).intdigest()
        return unsigned if unsigned < 2**63 else unsigned - 2**64

class RoundTripFare(BaseModel):
    outbound: OneWayFare
    inbound: OneWayFare
    
    @property
    def total_fare(self) -> float:
        return self.outbound.fare + self.inbound.fare
    
    @property
    def currency(self) -> str:
        return self.outbound.currency

class Schedule(BaseModel):
    origin: str
    destination: str
    departure_time: datetime
    arrival_time: datetime
    operating_flight_number: int
    marketing_flight_number: int

class ConcurrentResults(BaseModel):
    results: List[Any]
    execution_time: float
