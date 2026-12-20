"""Models of OCEA API data."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Literal, NotRequired, TypedDict, TypeGuard, cast

from .const import OCEA_TIME_ZONE
from .exceptions import OCEAApiError, OCEADataError, OCEAResidentIdentityError

_LOGGER = logging.getLogger(__name__)


class OCEAConsumptionRequest(TypedDict):
    """Date range and granularity for a consumption request."""

    debut: str
    fin: str
    granularity: str


class OCEADashboardConsumption(TypedDict, total=False):
    """Known fields of a dashboard consumption."""

    fluide: str
    valeur: object
    unite: str | None


class OCEAPdsResponse(TypedDict, total=False):
    """Point-of-measurement fields used for discovery."""

    id: str | None
    code: str | None
    fluide: str | None


class OCEADeviceResponse(TypedDict, total=False):
    """Physical device fields used to match a measurement point."""

    id: str | None
    pdsId: str | None
    numeroSerie: str | None
    datePose: str | None
    fc: float | None


class OCEAConsumptionBase(TypedDict, total=False):
    """Fields shared by the portal's dated consumption variants."""

    date: object
    valeur: object
    consentement: bool | None


class OCEAGenericConsumption(OCEAConsumptionBase):
    """Generic consumption identified by the portal."""

    type: Literal["ConsommationResponse"]
    isEstimated: NotRequired[bool | None]


class OCEAWaterConsumption(OCEAConsumptionBase):
    """Water consumption and its optional estimated leak."""

    type: Literal["ConsommationEauResponse"]
    isEstimated: NotRequired[bool | None]
    fuiteEstimee: NotRequired[str | int | float | None]


class OCEARfcConsumption(OCEAConsumptionBase):
    """Heating allocator consumption identified by the portal."""

    type: Literal["ConsommationRfcResponse"]
    isEstimated: NotRequired[bool | None]
    valeurCoefficientee: NotRequired[str | int | float | None]
    emplacement: NotRequired[str | None]


class OCEAUnclassifiedConsumption(OCEAConsumptionBase, total=False):
    """Compatible fallback when a response cannot be classified safely."""

    type: str | None
    isEstimated: object
    fuiteEstimee: str | int | float | None


type OCEAConsumptionItem = (
    OCEAGenericConsumption
    | OCEAWaterConsumption
    | OCEARfcConsumption
    | OCEAUnclassifiedConsumption
)


def is_water_consumption(item: OCEAConsumptionItem) -> TypeGuard[OCEAWaterConsumption]:
    """Identify a water item whose optional estimate flag has a known type."""
    estimated = item.get("isEstimated")
    return item.get("type") == "ConsommationEauResponse" and (
        estimated is None or isinstance(estimated, bool)
    )


def is_rfc_consumption(item: OCEAConsumptionItem) -> TypeGuard[OCEARfcConsumption]:
    """Identify an RFC item only when its optional fields have known types."""
    estimated = item.get("isEstimated")
    coefficient = item.get("valeurCoefficientee")
    location = item.get("emplacement")
    return (
        item.get("type") == "ConsommationRfcResponse"
        and (estimated is None or isinstance(estimated, bool))
        and (coefficient is None or (
            not isinstance(coefficient, bool) and isinstance(coefficient, (str, int, float))
        ))
        and (location is None or isinstance(location, str))
    )


def is_generic_consumption(item: OCEAConsumptionItem) -> TypeGuard[OCEAGenericConsumption]:
    """Identify a generic item whose optional estimate flag has a known type."""
    estimated = item.get("isEstimated")
    return item.get("type") == "ConsommationResponse" and (
        estimated is None or isinstance(estimated, bool)
    )


def has_leak_estimate(
    item: OCEAConsumptionItem,
) -> TypeGuard[OCEAWaterConsumption | OCEAUnclassifiedConsumption]:
    """Identify validated leak fields, including legacy unclassified items."""
    return "fuiteEstimee" in item


class OCEAConsumptionResponse(TypedDict, total=False):
    """Known fields of a measurement point's consumption response."""

    unite: str | None
    consommations: list[object]


@dataclass(frozen=True, slots=True)
class OCEADashboardData:
    """Validated dashboard consumption."""

    fluid: str
    value: Decimal | None
    unit: str | None
    raw: Mapping[str, object] = field(repr=False, compare=False)

    @classmethod
    def from_api(cls, data: OCEADashboardConsumption) -> OCEADashboardData:
        """Convert a validated dashboard item."""
        return cls(data.get("fluide", ""), _decimal(data.get("valeur")), data.get("unite"), data)


@dataclass(frozen=True, slots=True)
class OCEAPdsData:
    """A discovered measurement point before filtering unsupported fluids."""

    id: str
    code: str
    fluid: str | None
    raw: Mapping[str, object] = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", _required_pds_identifier({"id": self.id}, "id"))
        object.__setattr__(self, "code", _required_pds_code({"code": self.code}, "code"))

    @classmethod
    def from_api(cls, data: OCEAPdsResponse) -> OCEAPdsData:
        """Convert a validated point of measurement."""
        return cls(
            _required_pds_identifier(data, "id"),
            _required_pds_code(data, "code"),
            data.get("fluide"),
            data,
        )

    def as_meter(self, device: OCEADeviceData | None) -> OCEAMeter:
        """Validate selected meter metadata and attach the matching device."""
        return OCEAMeter.from_api(self.raw, device.raw if device is not None else None)


@dataclass(frozen=True, slots=True)
class OCEADeviceData:
    """Received physical device response matched to a measurement point."""

    id: str
    pds_code: str
    installation_day: date | None
    raw: Mapping[str, object] = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", _required_identifier({"id": self.id}, "id", "device identifier"))
        object.__setattr__(
            self, "pds_code", _required_pds_code({"pdsId": self.pds_code}, "pdsId")
        )
        if self.installation_day is not None and (
            not isinstance(self.installation_day, date)
            or isinstance(self.installation_day, datetime)
        ):
            raise OCEADataError("Invalid device installation date")

    @classmethod
    def from_api(cls, data: OCEADeviceResponse) -> OCEADeviceData:
        """Convert a validated device response."""
        return cls(
            _required_identifier(data, "id", "device identifier"),
            _required_pds_code(data, "pdsId"),
            parse_calendar_date(data["datePose"]) if data.get("datePose") is not None else None,
            data,
        )


@dataclass(frozen=True, slots=True)
class OCEAConsumptionData:
    """Common validated data for one dated consumption."""

    date: date | datetime | None
    value: Decimal | None
    consent: bool | None
    response_type: str | None
    raw: Mapping[str, object] = field(repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class OCEAGenericConsumptionData(OCEAConsumptionData):
    """A generic consumption item."""

    is_estimated: bool | None


@dataclass(frozen=True, slots=True)
class OCEAWaterConsumptionData(OCEAConsumptionData):
    """A water consumption item."""

    is_estimated: bool | None
    estimated_leak: Decimal | None


@dataclass(frozen=True, slots=True)
class OCEARfcConsumptionData(OCEAConsumptionData):
    """A heating allocator consumption item."""

    is_estimated: bool | None
    corrected_value: Decimal | None
    location: str | None


@dataclass(frozen=True, slots=True)
class OCEAUnclassifiedConsumptionData(OCEAConsumptionData):
    """An item with an unknown or insufficiently validated discriminator."""

    is_estimated: object
    estimated_leak: Decimal | None


type OCEAConsumptionDataItem = (
    OCEAGenericConsumptionData
    | OCEAWaterConsumptionData
    | OCEARfcConsumptionData
    | OCEAUnclassifiedConsumptionData
)


def _decimal(value: object) -> Decimal | None:
    """Convert an API number without treating missing or invalid values as zero."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        result = Decimal(str(value).replace(",", "."))
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


def _optional_decimal(value: object) -> Decimal | None:
    """Convert optional numeric metadata and report invalid supplied values."""
    result = _decimal(value)
    if value is not None and result is None:
        _LOGGER.warning("Invalid optional consumption value")
    return result


def parse_reading_date(value: object) -> date | datetime | None:
    """Parse a day or an instant, interpreting naive timestamps in Paris."""
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.utcoffset() is not None:
        return parsed
    candidates = [
        parsed.replace(tzinfo=OCEA_TIME_ZONE, fold=fold)
        for fold in (0, 1)
    ]
    valid = [
        candidate
        for candidate in candidates
        if candidate.astimezone(timezone.utc).astimezone(OCEA_TIME_ZONE).replace(tzinfo=None) == parsed
    ]
    if not valid or (len(valid) == 2 and valid[0].utcoffset() != valid[1].utcoffset()):
        return None
    return valid[0]


def _consumption_data(item: OCEAConsumptionItem) -> OCEAConsumptionDataItem:
    """Convert a validated item without assuming unknown variants are invalid."""
    common = (
        parse_reading_date(item.get("date")),
        _decimal(item.get("valeur")),
        item.get("consentement"),
        item.get("type"),
        item,
    )
    if is_water_consumption(item):
        return OCEAWaterConsumptionData(
            *common, is_estimated=item.get("isEstimated"),
            estimated_leak=_optional_decimal(item.get("fuiteEstimee")),
        )
    if not has_leak_estimate(item):
        if is_rfc_consumption(item):
            return OCEARfcConsumptionData(
                *common,
                is_estimated=item.get("isEstimated"),
                corrected_value=_optional_decimal(item.get("valeurCoefficientee")),
                location=item.get("emplacement"),
            )
        if is_generic_consumption(item):
            return OCEAGenericConsumptionData(*common, is_estimated=item.get("isEstimated"))
    return OCEAUnclassifiedConsumptionData(
        *common,
        is_estimated=item.get("isEstimated"),
        estimated_leak=_optional_decimal(item.get("fuiteEstimee")) if has_leak_estimate(item) else None,
    )


@dataclass(frozen=True, slots=True)
class OCEAConsumptionSeries:
    """A validated meter or dwelling consumption response."""

    unit: str | None
    items: tuple[OCEAConsumptionDataItem, ...]
    raw: Mapping[str, object] = field(repr=False, compare=False)
    complete: bool = True

    @classmethod
    def from_api(cls, data: OCEAConsumptionResponse) -> OCEAConsumptionSeries:
        """Convert validated consumption items into typed variants."""
        items: list[OCEAConsumptionDataItem] = []
        complete = True
        for item in data.get("consommations", []):
            try:
                if not isinstance(item, dict):
                    raise OCEADataError("Invalid meter consumption item")
                _validate_fields(
                    item,
                    {
                        "fuiteEstimee": (str, int, float, type(None)),
                        "consentement": (bool, type(None)),
                        "type": (str, type(None)),
                    },
                )
                items.append(_consumption_data(cast(OCEAConsumptionItem, item)))
            except OCEADataError:
                complete = False
                _LOGGER.warning("Ignoring an invalid OCEA consumption reading")
        return cls(unit=data.get("unite"), items=tuple(items), raw=data, complete=complete)


def _validate_fields(
    data: Mapping[str, object], fields: Mapping[str, tuple[type, ...]]
) -> None:
    """Validate present fields without rejecting unknown fields."""
    for key, allowed in fields.items():
        if key in data:
            value = data[key]
            if not isinstance(value, allowed) or (
                isinstance(value, bool) and bool not in allowed
            ):
                raise OCEADataError(f"Invalid API field: {key}")


def is_dashboard_consumption(data: dict[str, object]) -> TypeGuard[OCEADashboardConsumption]:
    """Validate fields used from a dashboard response."""
    _validate_fields(data, {"fluide": (str,), "unite": (str, type(None))})
    return True


def is_pds_response(data: dict[str, object]) -> TypeGuard[OCEAPdsResponse]:
    """Validate fields used from a measurement point response."""
    _required_pds_identifier(data, "id")
    _required_pds_code(data, "code")
    _validate_fields(
        data,
        {
            "fluide": (str, type(None)),
        },
    )
    return True


def is_device_response(data: dict[str, object]) -> TypeGuard[OCEADeviceResponse]:
    """Validate fields used from a device response."""
    _required_identifier(data, "id", "device identifier")
    _required_pds_code(data, "pdsId")
    if data.get("datePose") is not None:
        parse_calendar_date(data["datePose"])
    _validate_fields(
        data,
        {
            "id": (str, type(None)),
            "numeroSerie": (str, type(None)),
            "datePose": (str, type(None)),
            "fc": (int, float, type(None)),
        },
    )
    if isinstance(data.get("fc"), bool):
        raise OCEADataError("Invalid meter field: fc")
    return True


def is_consumption_response(data: dict[str, object]) -> TypeGuard[OCEAConsumptionResponse]:
    """Validate consumption fields used by the coordinator."""
    _validate_fields(data, {"unite": (str, type(None))})
    if "consommations" in data:
        items = data["consommations"]
        if not isinstance(items, list):
            raise OCEADataError("Invalid meter consumption list")
    return True


class OccupationStatus(StrEnum):
    """Indicative status derived from occupation dates."""

    CURRENT = "current"
    FUTURE = "future"
    ENDED = "ended"
    UNKNOWN = "unknown"


def _instant(value: object) -> datetime | None:
    """Parse an aware instant while preserving its original calendar date."""
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value)
    except ValueError:
        return None
    return result if result.utcoffset() is not None else None


@dataclass(frozen=True, slots=True)
class OCEAOccupation:
    """Untrusted occupation dates associated with a dwelling."""

    start: datetime | None
    end: datetime | None
    open_ended: bool

    @classmethod
    def from_api(cls, data: Mapping[str, object]) -> OCEAOccupation:
        """Parse dates without assuming absent or malformed values are valid."""
        return cls(
            start=_instant(data.get("dateDebut")),
            end=_instant(data.get("dateFin")),
            open_ended="dateFin" in data and data["dateFin"] is None,
        )

    def status(self, now: datetime) -> OccupationStatus:
        """Return a conservative, indicative status at an instant in UTC."""
        if self.start is None or (self.end is None and not self.open_ended):
            return OccupationStatus.UNKNOWN
        if self.end is not None and (self.end <= self.start or self.end == now):
            return OccupationStatus.UNKNOWN
        if self.start == now:
            return OccupationStatus.UNKNOWN
        if self.start > now:
            return OccupationStatus.FUTURE
        if self.end is not None and self.end < now:
            return OccupationStatus.ENDED
        return OccupationStatus.CURRENT


@dataclass(frozen=True, slots=True)
class OCEADwellingReference:
    """A dwelling reference and its occupations from the resident response."""

    id: str
    occupations: tuple[OCEAOccupation, ...]

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "id",
            _required_identifier({"id": self.id}, "id", "dwelling identifier"),
        )

    def status(self, now: datetime) -> OccupationStatus:
        """Only report a status if all its occupations agree."""
        statuses = {occupation.status(now) for occupation in self.occupations}
        return statuses.pop() if len(statuses) == 1 else OccupationStatus.UNKNOWN


@dataclass(frozen=True, slots=True)
class OCEAResident:
    """Resident identity and deduplicated dwelling references."""

    name: str
    dwellings: tuple[OCEADwellingReference, ...]
    id: str

    def __post_init__(self) -> None:
        try:
            resident_id = _required_identifier(
                {"id": self.id}, "id", "resident identifier"
            )
        except OCEAApiError as err:
            raise OCEAResidentIdentityError(str(err)) from err
        object.__setattr__(self, "id", resident_id)

    @classmethod
    def from_api(cls, data: Mapping[str, object]) -> OCEAResident:
        """Validate resident and occupation shapes at the API boundary."""
        resident = data.get("resident", {})
        if not isinstance(resident, dict):
            raise OCEADataError("Invalid resident response")
        resident = cast(dict[str, object], resident)
        name = resident.get("prenom", "")
        if not isinstance(name, str):
            raise OCEADataError("Invalid resident name")
        try:
            resident_id = _required_identifier(resident, "id", "resident identifier")
        except OCEAApiError as err:
            raise OCEAResidentIdentityError(str(err)) from err
        raw_occupations = data.get("occupations", [])
        if not isinstance(raw_occupations, list):
            raise OCEADataError("Invalid occupations response")
        dwellings: dict[str, list[OCEAOccupation]] = {}
        for raw in cast(list[object], raw_occupations):
            try:
                if not isinstance(raw, dict):
                    raise OCEADataError("Invalid occupation shape")
                occupation = cast(dict[str, object], raw)
                local_id = _required_identifier(
                    occupation, "logementId", "dwelling identifier"
                )
                dwellings.setdefault(local_id, []).append(
                    OCEAOccupation.from_api(occupation)
                )
            except OCEADataError as err:
                _LOGGER.warning(
                    "Ignoring invalid OCEA occupation: %s",
                    err,
                )
        return cls(
            name=name,
            dwellings=tuple(
                OCEADwellingReference(local_id, tuple(occupations))
                for local_id, occupations in dwellings.items()
            ),
            id=resident_id,
        )


@dataclass(frozen=True, slots=True)
class OCEAAddress:
    """Structured address returned by the dwelling endpoint."""

    street_number: str | None = None
    complement: str | None = None
    postal_code: str | None = None
    city: str | None = None
    country: str | None = None

    @property
    def display_name(self) -> str:
        """Format the available address components without inventing an address."""
        def clean(value: str | None) -> str:
            return " ".join(value.split()) if value else ""

        locality = " ".join(filter(None, (clean(self.postal_code), clean(self.city))))
        return ", ".join(filter(None, (
            clean(self.street_number), clean(self.complement), locality, clean(self.country)
        )))

    @classmethod
    def from_api(cls, data: Mapping[str, object]) -> OCEAAddress:
        """Validate and retain the available address components."""
        def field(key: str) -> str | None:
            return _optional_presentation_string(data, key)

        return cls(
            street_number=field("numeroRue"),
            complement=field("complement"),
            postal_code=field("codePostal"),
            city=field("ville"),
            country=field("pays"),
        )


@dataclass(frozen=True, slots=True)
class OCEADwellingDetails:
    """Validated details used to distinguish an accessible dwelling."""

    id: str
    address: OCEAAddress
    building: str | None = None
    floor: str | None = None
    door_number: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "id",
            _required_identifier({"id": self.id}, "id", "dwelling identifier"),
        )
        if not isinstance(self.address, OCEAAddress):
            raise OCEADataError("Invalid dwelling address")

    @classmethod
    def from_api(cls, data: Mapping[str, object]) -> OCEADwellingDetails:
        """Parse the available address and location from dwelling details."""
        local = data.get("local")
        if not isinstance(local, dict):
            raise OCEADataError("Invalid dwelling details")
        local_id = _required_identifier(local, "id", "dwelling identifier")
        address = local.get("adresse")
        if not isinstance(address, dict):
            raise OCEADataError("Invalid dwelling address")
        local = cast(dict[str, object], local)
        return cls(
            id=local_id,
            address=OCEAAddress.from_api(cast(dict[str, object], address)),
            building=_optional_presentation_string(local, "batiment"),
            floor=_optional_presentation_string(local, "etage"),
            door_number=_optional_presentation_string(local, "numeroPorte"),
        )


@dataclass(frozen=True, slots=True)
class OCEADwelling:
    """A dwelling identified by its OCEA local ID, merged from all endpoints."""

    id: str
    address: OCEAAddress
    occupations: tuple[OCEAOccupation, ...]
    building: str | None = None
    floor: str | None = None
    door_number: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "id",
            _required_identifier({"id": self.id}, "id", "dwelling identifier"),
        )
        if not isinstance(self.address, OCEAAddress):
            raise OCEADataError("Invalid dwelling address")

    @classmethod
    def from_sources(
        cls, reference: OCEADwellingReference, details: OCEADwellingDetails
    ) -> OCEADwelling:
        """Merge the resident reference with the dwelling details."""
        if reference.id != details.id:
            raise OCEADataError("Dwelling identifier does not match reference")
        return cls(
            reference.id,
            details.address,
            reference.occupations,
            details.building,
            details.floor,
            details.door_number,
        )

    def status(self, now: datetime) -> OccupationStatus:
        """Only report a status if all its occupations agree."""
        statuses = {occupation.status(now) for occupation in self.occupations}
        return statuses.pop() if len(statuses) == 1 else OccupationStatus.UNKNOWN


@dataclass(frozen=True, slots=True)
class OCEADwellingFluids:
    """Validated fluids advertised by the dwelling endpoint."""

    fluids: tuple[str, ...]

    @classmethod
    def from_api(cls, data: Mapping[str, object]) -> OCEADwellingFluids:
        """Parse the advertised fluids without requiring address details."""
        fluids = data.get("fluidesRestitues")
        if not isinstance(fluids, list):
            raise OCEADataError("Invalid dwelling fluids")
        result: list[str] = []
        for item in fluids:
            if not isinstance(item, dict) or not isinstance(item.get("fluide"), str):
                raise OCEADataError("Invalid dwelling fluid")
            result.append(item["fluide"])
        return cls(fluids=tuple(result))


def _optional_string(
    data: Mapping[str, object], key: str, *, context: str = "meter"
) -> str | None:
    value = data.get(key)
    if value is not None and not isinstance(value, str):
        raise OCEADataError(f"Invalid {context} field: {key}")
    return value


def _optional_presentation_string(data: Mapping[str, object], key: str) -> str | None:
    """Return optional display text, treating null and malformed values as absent."""
    value = data.get(key)
    return value if isinstance(value, str) else None


def _optional_identifier(
    data: Mapping[str, object], key: str, description: str
) -> str | None:
    """Validate and trim an optional opaque identifier."""
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise OCEADataError(f"Invalid {description}")
    return value.strip()


def _required_identifier(
    data: Mapping[str, object], key: str, description: str
) -> str:
    """Require a nonempty opaque identifier."""
    value = _optional_identifier(data, key, description)
    if value is None:
        raise OCEADataError(f"Missing {description}")
    return value


def _required_pds_identifier(data: Mapping[str, object], key: str) -> str:
    """Require an opaque string PDS identifier."""
    return _required_identifier(data, key, "PDS identifier")


def _required_pds_code(data: Mapping[str, object], key: str) -> str:
    """Require an opaque string PDS code."""
    return _required_identifier(data, key, "PDS code")


def parse_calendar_date(value: object) -> date:
    """Parse an OCEA calendar day without exposing its source value."""
    if not isinstance(value, str):
        raise OCEADataError("Missing or invalid OCEA date")
    try:
        if len(value) == 10:
            return date.fromisoformat(value)
        return datetime.fromisoformat(value).date()
    except ValueError as err:
        raise OCEADataError("Missing or invalid OCEA date") from err


def _optional_number(data: Mapping[str, object], key: str) -> float | None:
    value = data.get(key)
    if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))):
        raise OCEADataError(f"Invalid meter field: {key}")
    return value


@dataclass(frozen=True, slots=True)
class OCEAPds:
    """OCEA point of measurement metadata."""

    id: str
    code: str
    fluid: str
    location: str | None = None
    reading_type: str | None = None
    fce: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "id", _required_identifier({"id": self.id}, "id", "PDS identifier")
        )
        object.__setattr__(self, "code", _required_pds_code({"code": self.code}, "code"))

    @classmethod
    def from_api(cls, data: Mapping[str, object]) -> OCEAPds:
        """Build a PDS model from an OCEA response."""
        return cls(
            id=_required_pds_identifier(data, "id"),
            code=_required_pds_code(data, "code"),
            fluid=str(data.get("fluide", "")),
            location=_optional_string(data, "emplacement"),
            reading_type=_optional_string(data, "typeReleve"),
            fce=_optional_number(data, "fce"),
        )


@dataclass(frozen=True, slots=True)
class OCEADevice:
    """OCEA physical device."""

    id: str
    installation_date: str | None
    serial_number: str | None = None
    correction_factor: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "id",
            _required_identifier({"id": self.id}, "id", "device identifier"),
        )
        if self.installation_date is not None:
            parse_calendar_date(self.installation_date)

    @classmethod
    def from_api(cls, data: Mapping[str, object]) -> OCEADevice:
        """Build a physical device from its API metadata."""
        device_id = _required_identifier(data, "id", "device identifier")
        installation_date = _optional_string(data, "datePose")
        if installation_date is not None:
            parse_calendar_date(installation_date)
        return cls(
            id=device_id,
            serial_number=_optional_string(data, "numeroSerie"),
            installation_date=installation_date,
            correction_factor=_optional_number(data, "fc"),
        )


@dataclass(frozen=True, slots=True)
class OCEAMeter:
    """One OCEA PDS reading associated with an optional physical device."""

    pds: OCEAPds
    device: OCEADevice | None = None

    @classmethod
    def from_api(
        cls,
        pds_data: Mapping[str, object],
        device_data: Mapping[str, object] | None,
    ) -> OCEAMeter:
        """Build a meter model from PDS and device responses."""
        pds = OCEAPds.from_api(pds_data)
        if device_data is not None and _required_pds_code(device_data, "pdsId") != pds.code:
            raise OCEADataError("Device PDS code does not match measurement point")
        if device_data is None:
            return cls(pds=pds)
        return cls(pds=pds, device=OCEADevice.from_api(device_data))
