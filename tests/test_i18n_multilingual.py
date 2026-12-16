import json
import re
from decimal import Decimal
from pathlib import Path
import pytest
from config import TestingConfig
from app import create_app
from app.extensions import db
from app.models import Admin, FoodCategory, FoodItem, Restaurant, RestaurantTable


def _flatten_keys(d: dict, prefix: str = "") -> set[str]:
    keys = set()
    for k, v in d.items():
        full = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            keys |= _flatten_keys(v, full)
        else:
            keys.add(full)
    return keys


def test_translation_json_files_have_complete_matching_keys():
    root = Path(__file__).resolve().parent.parent / "translations"
    en = json.loads((root / "en.json").read_text(encoding="utf-8"))
    gu = json.loads((root / "gu.json").read_text(encoding="utf-8"))
    hi = json.loads((root / "hi.json").read_text(encoding="utf-8"))

    en_keys = _flatten_keys(en)
    assert _flatten_keys(gu) == en_keys
    assert _flatten_keys(hi) == en_keys
    assert en["meta"]["native_name"] == "English"
    assert gu["meta"]["native_name"] == "ગુજરાતી"
    assert hi["meta"]["native_name"] == "हिन्दी"


@pytest.fixture()
def i18n_app(tmp_path):
    class TempI18nConfig(TestingConfig):
        QR_FOLDER = str(tmp_path / "qrcodes")
        UPLOAD_FOLDER = str(tmp_path / "uploads")

    app = create_app(TempI18nConfig)
    with app.app_context():
        db.create_all()
        rest = Restaurant(name="Saffron & Ember Kitchen", tagline="Craft Bistro")
        db.session.add(rest)
        db.session.flush()

        adm = Admin(
            restaurant_id=rest.id,
            username="i18n_admin",
            email="i18n@test.local",
            full_name="Store Manager",
            role="admin",
        )
        adm.set_password("StrongI18n!123")
        db.session.add(adm)

        cat = FoodCategory(
            restaurant_id=rest.id,
            name="Wood-Fired Pizzas",
            name_gu="વુડ-ફાયર્ડ પિઝા",
            name_hi="वुड-फ़ायर्ड पिज़्ज़ा",
            slug="pizzas",
        )
        db.session.add(cat)
        db.session.flush()

        configured_dish = FoodItem(
            restaurant_id=rest.id,
            category_id=cat.id,
            name="Burrata Margherita",
            name_gu="બુરાટા માર્ગેરિટા",
            name_hi="बुराटा मार्गेरिटा",
            short_desc="Fresh burrata & basil.",
            short_desc_gu="તાજું બુરાટા અને તુલસી.",
            short_desc_hi="ताज़ा बुराटा और तुलसी।",
            description="Classic wood-fired pizza.",
            description_gu="ક્લાસિક પિઝા.",
            description_hi="क्लासिक पिज़्ज़ा।",
            price=Decimal("18.50"),
            is_bestseller=True,
            is_available=True,
        )
        unconfigured_dish = FoodItem(
            restaurant_id=rest.id,
            category_id=cat.id,
            name="Chef Special Truffle Brioche",
            short_desc="Untranslated custom item.",
            description="Custom chef item.",
            price=Decimal("14.00"),
            is_available=True,
        )
        db.session.add_all([configured_dish, unconfigured_dish])

        tbl = RestaurantTable(
            restaurant_id=rest.id,
            table_number="T-01",
            zone="Main Dining",
            capacity=4,
            qr_token="i18n-qr-01",
        )
        db.session.add(tbl)
        db.session.commit()

    yield app

    with app.app_context():
        db.session.remove()
        db.drop_all()


def _csrf(client, path="/menu") -> str:
    html = client.get(path).get_data(as_text=True)
    m = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
    assert m
    return m.group(1)


def test_multilingual_customer_cart_preservation_and_qr_flow(i18n_app):
    cust = i18n_app.test_client()

    # 1. Default language for new visitors is English
    home_html = cust.get("/").get_data(as_text=True)
    assert '<html lang="en">' in home_html
    assert "English" in home_html
    assert "ગુજરાતી" in home_html
    assert "हिन्दी" in home_html

    # 2. QR scan shows language welcome chooser & identifies T-01
    scan_html = cust.get("/table/i18n-qr-01", follow_redirects=True).get_data(as_text=True)
    assert "qrLanguageWelcomeModal" in scan_html
    assert "T-01" in scan_html

    # 3. Add item to cart in English
    tok = _csrf(cust, "/menu")
    add_res = cust.post(
        "/api/cart/add",
        headers={"X-CSRFToken": tok},
        json={"food_item_id": 1, "quantity": 2},
    )
    assert add_res.status_code == 200
    assert add_res.get_json()["total_qty"] == 2

    # 4. Switch to Gujarati without losing cart
    sw_gu = cust.post("/api/language", headers={"X-CSRFToken": tok}, json={"lang": "gu"})
    assert sw_gu.status_code == 200
    assert sw_gu.get_json()["lang"] == "gu"

    menu_gu = cust.get("/menu").get_data(as_text=True)
    assert '<html lang="gu">' in menu_gu
    assert "ડિજિટલ મેનુ" in menu_gu
    assert "વુડ-ફાયર્ડ પિઝા" in menu_gu
    assert "બુરાટા માર્ગેરિટા" in menu_gu
    # Unconfigured custom dish name must NOT be machine-translated
    assert "Chef Special Truffle Brioche" in menu_gu

    # Cart still has 2 items
    cart_gu = cust.get("/cart").get_data(as_text=True)
    assert "તમારી ડાઇનિંગ ટ્રે" in cart_gu
    assert cust.get("/api/cart").get_json()["total_qty"] == 2

    # 5. Switch to Hindi without losing cart, place order, verify customer-entered name untouched
    sw_hi = cust.post("/api/language", headers={"X-CSRFToken": tok}, json={"lang": "hi"})
    assert sw_hi.status_code == 200
    menu_hi = cust.get("/menu").get_data(as_text=True)
    assert '<html lang="hi">' in menu_hi
    assert "डिजिटल मेनू" in menu_hi
    assert "बुराटा मार्गेरिटा" in menu_hi

    ord_res = cust.post(
        "/api/orders",
        headers={"X-CSRFToken": tok},
        json={"customer_name": "Kiran Patel", "notes": "No spicy chili"},
    )
    assert ord_res.status_code == 201
    code = ord_res.get_json()["order_code"]

    track_hi = cust.get(f"/track-order?code={code}").get_data(as_text=True)
    assert "लाइव किचन स्थिति" in track_hi
    assert "Kiran Patel" in track_hi
    assert "No spicy chili" in track_hi

    # Localized error message check in Hindi
    bad_cart = cust.post("/api/cart/add", headers={"X-CSRFToken": tok}, json={"food_item_id": 999, "quantity": 1})
    assert bad_cart.status_code == 400
    assert "व्यंजन मौजूद नहीं है" in bad_cart.get_json()["error"]


def test_staff_profile_persists_language_across_admin_and_kitchen(i18n_app):
    staff_client = i18n_app.test_client()
    tok = _csrf(staff_client, "/admin/login")
    res = staff_client.post(
        "/admin/login",
        data={"csrf_token": tok, "username": "i18n_admin", "password": "StrongI18n!123"},
        follow_redirects=False,
    )
    assert res.status_code == 302

    # Switch to Gujarati -> persists to Admin.preferred_lang in DB
    adm_tok = _csrf(staff_client, "/admin/dashboard")
    assert staff_client.post(
        "/api/language",
        headers={"X-CSRFToken": adm_tok},
        json={"lang": "gu"},
    ).status_code == 200

    with i18n_app.app_context():
        adm = Admin.query.filter_by(username="i18n_admin").first()
        assert adm.preferred_lang == "gu"

    # Admin dashboard & Kitchen dashboard render in Gujarati
    adm_html = staff_client.get("/admin/dashboard").get_data(as_text=True)
    assert "સંચાલન સારાંશ" in adm_html
    kds_html = staff_client.get("/kitchen").get_data(as_text=True)
    assert "કિચન ડિસ્પ્લે સિસ્ટમ" in kds_html

    # Fresh browser client logging in as same admin restores Gujarati from profile
    fresh_client = i18n_app.test_client()
    tok2 = _csrf(fresh_client, "/admin/login")
    fresh_client.post(
        "/admin/login",
        data={"csrf_token": tok2, "username": "i18n_admin", "password": "StrongI18n!123"},
        follow_redirects=False,
    )
    restored_html = fresh_client.get("/admin/dashboard").get_data(as_text=True)
    assert '<html lang="gu">' in restored_html
    assert "સંચાલન સારાંશ" in restored_html
