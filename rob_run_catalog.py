"""Offline ROB RUN collections snapshot supplied from a MetaForge page extract.

This partial snapshot is not a live API import: three rows could not be
reconstructed from the available extract. MetaForge notes prices can change
with game patches; callers must display that warning and link to the source.
"""
from dataclasses import dataclass
import unicodedata


SOURCE_URL = "https://metaforge.app/rob-run/collections"
EXPECTED_COLLECTION_COUNT = 34
MISSING_COLLECTIONS = ("Field Ration", "SUGI Earrings", "MAFFI Earrings")
FRESHNESS_NOTE = (
    "Snapshot transcribed from a user-provided MetaForge page extract; its source "
    "capture date was not included. Values can change with game patches."
)


@dataclass(frozen=True, slots=True)
class ItemNeed:
    name: str
    quantity: int = 1


@dataclass(frozen=True, slots=True)
class Collection:
    key: str
    title: str
    items: tuple[ItemNeed, ...]
    items_sell_for: int
    crate_name: str
    crate_value: int

    @property
    def gain(self) -> int:
        return self.crate_value - self.items_sell_for


COLLECTIONS: tuple[Collection, ...] = (
    Collection("nightfall-knife", "Nightfall Collectible Knife", (
        ItemNeed("Nightfall Collectible Knife"), ItemNeed("SkyDragon Lighter"),
        ItemNeed("DUCHEE Perfume")), 68_830, "Collection Crate", 500_000),
    Collection("high-precision-stove", "High-precision Stove", (
        ItemNeed("High-precision Stove"), ItemNeed("Joker's Choice Deck"),
        ItemNeed("Refined Gunpowder Kit")), 75_460, "Collection Crate", 500_000),
    Collection("mask-comic", "MASK Comic Book", (
        ItemNeed("MASK Comic Book"), ItemNeed("PENARAI Necklace"),
        ItemNeed("Royal Motors Emblem")), 77_390, "Collection Crate", 500_000),
    Collection("premium-car-compressor", "Premium Car Compressor", (
        ItemNeed("Premium Car Compressor"), ItemNeed("Tuver Phone"),
        ItemNeed("Modern Tactical Binoculars")), 77_660, "Collection Crate", 500_000),
    Collection("collectitoy-ta", "CollectiToy x TA", (
        ItemNeed("CollectiToy x TA"), ItemNeed("Premium Dashcam"),
        ItemNeed("Eason McKinley Card")), 77_732, "Collection Crate", 500_000),
    Collection("krystal-authority", "Krystal Authority Bottle", (
        ItemNeed("Krystal Authority Bottle"), ItemNeed("POLEX Watch"),
        ItemNeed("Playgirl Condoms")), 79_762, "Collection Crate", 500_000),
    Collection("beat-head-headphones", "Beat Head Headphones", (
        ItemNeed("Beat Head Headphones"), ItemNeed("Tactical Carabiner"),
        ItemNeed("Drone Controller")), 82_806, "Collection Crate", 500_000),
    Collection("pd-station-laptop", "PD STATION Laptop", (
        ItemNeed("PD STATION Laptop"), ItemNeed("Pit Bull Bobblehead"),
        ItemNeed("PRIDE Ring")), 84_592, "Collection Crate", 500_000),
    Collection("dental-loupes", "Dental Loupes", (
        ItemNeed("Dental Loupes"), ItemNeed("Synthetic Gun Grease"),
        ItemNeed("Collectible Multitool")), 87_464, "Collection Crate", 500_000),
    Collection("opaline-magazine", "OPALINE Magazine", (
        ItemNeed("OPALINE Magazine"), ItemNeed("AMINA Earrings"),
        ItemNeed("Cosmetic Ampule")), 91_282, "Collection Crate", 500_000),
    Collection("deity-car-perfume", "Deity Statue · Car Perfume", (
        ItemNeed("Deity Statue"), ItemNeed("Car Perfume"), ItemNeed("Racer Keychain")),
        9_060, "Collection Crate", 150_000),
    Collection("professional-cleaning-kit", "Professional Gun Cleaning Kit", (
        ItemNeed("Professional Gun Cleaning Kit"), ItemNeed("Professional Gun Grease"),
        ItemNeed("Ballistic Chronograph")), 10_104, "Collection Crate", 150_000),
    Collection("digital-soul-comic", "DIGITAL SOUL Comic Book", (
        ItemNeed("DIGITAL SOUL Comic Book"), ItemNeed("LACROCAS Perfume"),
        ItemNeed("Zipit Condoms")), 11_282, "Collection Crate", 150_000),
    Collection("deity-medical", "Deity Statue · Medical Items", (
        ItemNeed("Deity Statue"), ItemNeed("Vial With Liquid"),
        ItemNeed("Glucometer")), 11_406, "Collection Crate", 150_000),
    Collection("cyber-knife", "Cyber Collectible Knife", (
        ItemNeed("Cyber Collectible Knife"), ItemNeed("Standard Gunpowder Kit"),
        ItemNeed("Reinforced Carabiner")), 13_228, "Collection Crate", 150_000),
    Collection("collectitoy-three", "CollectiToy #3 Figure", (
        ItemNeed("CollectiToy #3 Figure"), ItemNeed("Old Huba Cigars"),
        ItemNeed("Mystic Card Chronicles Deck")), 13_326, "Collection Crate", 150_000),
    Collection("steering-wheel", "Steering Wheel", (
        ItemNeed("Steering Wheel"), ItemNeed("Dashcam"), ItemNeed("HUBRID Laptop")),
        15_316, "Collection Crate", 150_000),
    Collection("eclipse-bottle", "Eclipse Bottle", (
        ItemNeed("Eclipse Bottle"), ItemNeed("PENARAI Watch"),
        ItemNeed("REFIER Necklace")), 15_528, "Collection Crate", 150_000),
    Collection("ztx-console", "ZTX Console", (
        ItemNeed("ZTX Console"), ItemNeed("DS MAX Headphones"), ItemNeed("MAFFI Ring")),
        17_974, "Collection Crate", 150_000),
    Collection("old-pocket-bottle-bundle", "Old Pocket Bottle Bundle", (
        ItemNeed("Old Pocket Bottle", 4), ItemNeed("Premium Multitool"),
        ItemNeed("RedOlive Lighter", 2)), 27_632, "Collection Crate", 150_000),
    Collection("vial-supplements", "Vial With Supplements", (
        ItemNeed("Vial With Supplements"), ItemNeed("Vial With Vaccine"),
        ItemNeed("Ophthalmoscope"), ItemNeed("Medications", 10)),
        1_126, "Collection Crate", 50_000),
    Collection("thermometer-illegal-drug", "Thermometer", (
        ItemNeed("Thermometer"), ItemNeed("Vial With Illegal Drug"),
        ItemNeed("Burex Condoms"), ItemNeed("Medications", 10)),
        1_230, "Collection Crate", 50_000),
    Collection("electronics-airp", "Electronics · AIR-P Laptop", (
        ItemNeed("Electronics", 10), ItemNeed("AIR-P Laptop"),
        ItemNeed("G-FLOW Smartphone"), ItemNeed("AIRHEADS Headphones")),
        1_266, "Collection Crate", 50_000),
    Collection("spark-plugs", "Spark Plugs", (
        ItemNeed("Spark Plugs"), ItemNeed("Car Headlight"), ItemNeed("DW-04"),
        ItemNeed("Car Parts", 10)), 1_356, "Collection Crate", 50_000),
    Collection("cheap-car-stereo", "Cheap Car Stereo", (
        ItemNeed("Cheap Car Stereo"), ItemNeed("Affordable Dashcam"),
        ItemNeed("Hanging Dice"), ItemNeed("Car Parts", 10)),
        1_380, "Collection Crate", 50_000),
    Collection("black-pirate-bottle", "Black Pirate Bottle", (
        ItemNeed("Black Pirate Bottle"), ItemNeed("Severka Bottle"),
        ItemNeed("Happy Forester Bottle"), ItemNeed("Alcohol", 10)),
        1_440, "Collection Crate", 50_000),
    Collection("fine-wine-bottle", "Fine Wine Bottle", (
        ItemNeed("Fine Wine Bottle"), ItemNeed("Diamond Breeze Bottle"),
        ItemNeed("Omega Bottle"), ItemNeed("Alcohol", 10)),
        1_458, "Collection Crate", 50_000),
    Collection("carabiner-set", "Carabiner Set", (
        ItemNeed("Carabiner Set", 10), ItemNeed("Camping Stove"),
        ItemNeed("Snap-Snap Lighter"), ItemNeed("Steel Carabiner")),
        1_494, "Collection Crate", 50_000),
    Collection("electronics-keyten", "Electronics · Key-Ten-Do Console", (
        ItemNeed("Electronics", 10), ItemNeed("Key-Ten-Do Console"),
        ItemNeed("MS MIC Headphones"), ItemNeed("D-MAX Smartphone")),
        1_506, "Collection Crate", 50_000),
    Collection("gun-cleaning-kit", "Gun Cleaning Kit", (
        ItemNeed("Gun Cleaning Kit"), ItemNeed("Gun Grease"),
        ItemNeed("Basic Gunpowder Kit"), ItemNeed("Weapon Parts", 10)),
        1_570, "Rare Collection Crate", 50_000),
    Collection("gyroscope", "Gyroscope", (
        ItemNeed("Gyroscope"), ItemNeed("Modern Compass"),
        ItemNeed("Imperial Collectible Knife"), ItemNeed("Weapon Parts", 10)),
        1_840, "Collection Crate", 50_000),
)


def _normalize(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def search_collections(query: str | None = None) -> tuple[Collection, ...]:
    """Search collection titles, crate names, and required item names offline."""
    if query is None:
        return COLLECTIONS
    if not isinstance(query, str):
        raise TypeError("Collection search must be text")
    if not query.strip():
        return COLLECTIONS
    needle = _normalize(query)
    matches = []
    for collection in COLLECTIONS:
        haystack = _normalize(" ".join((
            collection.title, collection.crate_name,
            *(item.name for item in collection.items),
        )))
        if needle in haystack:
            matches.append(collection)
    return tuple(matches)


def validate_catalog(collections: tuple[Collection, ...] = COLLECTIONS) -> None:
    """Reject malformed imported rows instead of showing misleading values."""
    keys = set()
    for collection in collections:
        if (not isinstance(collection, Collection) or not collection.key
                or collection.key in keys or not collection.title
                or not collection.items or len(collection.items) > 10
                or type(collection.items_sell_for) is not int or collection.items_sell_for < 0
                or type(collection.crate_value) is not int or collection.crate_value <= 0
                or not collection.crate_name):
            raise ValueError("Invalid ROB RUN collection entry")
        keys.add(collection.key)
        for item in collection.items:
            if (not isinstance(item, ItemNeed) or not item.name
                    or type(item.quantity) is not int or item.quantity <= 0):
                raise ValueError("Invalid ROB RUN collection item")
        if collection.gain != collection.crate_value - collection.items_sell_for:
            raise ValueError("ROB RUN collection gain does not match its listed values")


validate_catalog()
if len(COLLECTIONS) + len(MISSING_COLLECTIONS) != EXPECTED_COLLECTION_COUNT:
    raise ValueError("ROB RUN catalog completeness metadata does not match its records")


__all__ = [
    "SOURCE_URL", "EXPECTED_COLLECTION_COUNT", "MISSING_COLLECTIONS", "FRESHNESS_NOTE",
    "ItemNeed", "Collection", "COLLECTIONS",
    "search_collections", "validate_catalog",
]
