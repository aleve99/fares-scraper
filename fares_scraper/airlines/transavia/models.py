from typing import List, Optional
from pydantic import BaseModel, Field


class TransaviaAirport(BaseModel):
    code: str
    officialName: Optional[str] = None
    destinationName: Optional[str] = None
    countryName: Optional[str] = None
    model_config = {"extra": "ignore"}


class TransaviaCalendarDay(BaseModel):
    date: str
    price: Optional[float] = None
    type: Optional[str] = None
    model_config = {"extra": "ignore"}


class TransaviaCalendarResponse(BaseModel):
    data: List[TransaviaCalendarDay] = Field(default_factory=list)
    model_config = {"extra": "ignore"}


class TransaviaFlightItem(BaseModel):
    isoLang: Optional[str] = None
    value: Optional[str] = None
    departureDateTime: Optional[str] = None
    arrivalDateTime: Optional[str] = None
    duration: Optional[str] = None
    flightNumber: Optional[str] = None
    formattedPrice: Optional[str] = None
    price: Optional[float] = None
    availabilityCount: Optional[int] = None
    fareClass: Optional[str] = None
    fareCode: Optional[str] = None
    model_config = {"extra": "ignore"}


class TransaviaFlightAvailabilityResponse(BaseModel):
    data: List[TransaviaFlightItem] = Field(default_factory=list)
    model_config = {"extra": "ignore"}
