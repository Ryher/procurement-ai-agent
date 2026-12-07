"""Demo data (SPEC §4.2).

The seed only inserts into empty tables and never resets `spent`. To reset the demo, run
`docker compose down -v` (this drops the database volume).
"""

from decimal import Decimal

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session, sessionmaker

from procurement_agent.db.models import Article, Base, CostCenter

# (sku, name, description, category, unit_price, unit)
ARTICLES: list[tuple[str, str, str, str, str, str]] = [
    # IT hardware
    (
        "IT-LAP-14",
        'Laptop 14" Standard',
        "14-inch business laptop, 16 GB RAM, 512 GB SSD",
        "it_hardware",
        "1100.00",
        "piece",
    ),
    (
        "IT-LAP-16",
        'Laptop 16" Pro',
        "16-inch high-performance laptop, 32 GB RAM, 1 TB SSD, for design and development",
        "it_hardware",
        "1900.00",
        "piece",
    ),
    (
        "IT-MON-24",
        'Monitor 24"',
        "24-inch Full HD office monitor",
        "it_hardware",
        "180.00",
        "piece",
    ),
    (
        "IT-MON-27",
        'Monitor 27" 4K',
        "27-inch 4K monitor, height adjustable",
        "it_hardware",
        "320.00",
        "piece",
    ),
    (
        "IT-DOCK-USBC",
        "USB-C Docking Station",
        "Docking station with two display outputs, Ethernet and USB ports",
        "it_hardware",
        "190.00",
        "piece",
    ),
    (
        "IT-KBD-STD",
        "Keyboard",
        "Wired USB keyboard, German QWERTZ layout",
        "it_hardware",
        "35.00",
        "piece",
    ),
    ("IT-MOU-STD", "Mouse", "Wired optical USB mouse", "it_hardware", "20.00", "piece"),
    ("IT-MOU-ERG", "Ergonomic Mouse", "Vertical wireless mouse", "it_hardware", "70.00", "piece"),
    (
        "IT-HS-BT",
        "Headset",
        "Bluetooth headset with noise-cancelling microphone",
        "it_hardware",
        "120.00",
        "piece",
    ),
    ("IT-PHN-STD", "Smartphone", "Business smartphone, 128 GB", "it_hardware", "600.00", "piece"),
    ("IT-TAB-11", 'Tablet 11"', "11-inch tablet with stylus", "it_hardware", "550.00", "piece"),
    # Office supplies
    (
        "OFF-PAP-A4",
        "Copy Paper A4",
        "A4 copy paper, 80 g/m2, box of 5 x 500 sheets",
        "office_supplies",
        "25.00",
        "pack",
    ),
    (
        "OFF-PEN-BLU",
        "Ballpoint Pens, blue",
        "Pack of 10 blue ballpoint pens",
        "office_supplies",
        "8.00",
        "pack",
    ),
    (
        "OFF-NB-A5",
        "Notebook A5",
        "Pack of 5 dotted A5 notebooks",
        "office_supplies",
        "12.00",
        "pack",
    ),
    (
        "OFF-STK-76",
        "Sticky Notes",
        "Pack of 12 sticky note pads, 76 x 76 mm",
        "office_supplies",
        "6.00",
        "pack",
    ),
    (
        "OFF-BND-A4",
        "Ring Binders A4",
        "Pack of 5 A4 ring binders",
        "office_supplies",
        "15.00",
        "pack",
    ),
    (
        "OFF-WB-MRK",
        "Whiteboard Markers",
        "Pack of 4 whiteboard markers, assorted colors",
        "office_supplies",
        "10.00",
        "pack",
    ),
    # Furniture
    (
        "FUR-CHR-ERG",
        "Ergonomic Office Chair",
        "Office chair with lumbar support and adjustable armrests",
        "furniture",
        "450.00",
        "piece",
    ),
    (
        "FUR-CHR-STD",
        "Standard Office Chair",
        "Basic swivel office chair",
        "furniture",
        "190.00",
        "piece",
    ),
    (
        "FUR-DSK-STD",
        "Office Desk",
        "Fixed-height office desk, 160 x 80 cm",
        "furniture",
        "350.00",
        "piece",
    ),
    (
        "FUR-DSK-ELE",
        "Height-Adjustable Desk",
        "Electric sit-stand desk, 160 x 80 cm",
        "furniture",
        "650.00",
        "piece",
    ),
    (
        "FUR-CAB-LCK",
        "Lockable Cabinet",
        "Steel filing cabinet with lock, 3 shelves",
        "furniture",
        "280.00",
        "piece",
    ),
    ("FUR-LMP-DSK", "Desk Lamp", "LED desk lamp, dimmable", "furniture", "45.00", "piece"),
    # Software
    (
        "SW-OFF-1Y",
        "Office Suite License (1 year)",
        "Word processing, spreadsheets and email, per user",
        "software",
        "120.00",
        "license",
    ),
    (
        "SW-DES-1Y",
        "Design Software License (1 year)",
        "Professional graphics and layout software, per user",
        "software",
        "700.00",
        "license",
    ),
    (
        "SW-PM-1Y",
        "Project Management Tool License (1 year)",
        "Task boards and timelines, per user",
        "software",
        "150.00",
        "license",
    ),
    (
        "SW-AV-1Y",
        "Antivirus License (1 year)",
        "Endpoint protection, per device",
        "software",
        "40.00",
        "license",
    ),
]

# (code, name, annual_budget, spent): remaining budgets chosen so every demo scenario triggers.
COST_CENTERS: list[tuple[str, str, str, str]] = [
    ("MKT-100", "Marketing", "20000.00", "16500.00"),  # remaining 3,500
    ("SAL-200", "Sales", "30000.00", "10000.00"),  # remaining 20,000
    ("IT-300", "IT", "80000.00", "40000.00"),  # remaining 40,000
    ("HR-400", "HR", "10000.00", "2000.00"),  # remaining 8,000
]


def _is_empty(session: Session, model: type[Base]) -> bool:
    return session.scalar(select(func.count()).select_from(model)) == 0


def seed(session: Session) -> None:
    if _is_empty(session, Article):
        session.add_all(
            Article(
                sku=sku,
                name=name,
                description=description,
                category=category,
                unit_price=Decimal(price),
                unit=unit,
                active=True,
            )
            for sku, name, description, category, price, unit in ARTICLES
        )
    if _is_empty(session, CostCenter):
        session.add_all(
            CostCenter(code=code, name=name, annual_budget=Decimal(budget), spent=Decimal(spent))
            for code, name, budget, spent in COST_CENTERS
        )
    session.commit()


def init_db(engine: Engine, session_factory: sessionmaker[Session]) -> None:
    """Create tables (no migrations, SPEC §1) and insert the demo data."""
    Base.metadata.create_all(engine)
    with session_factory() as session:
        seed(session)
