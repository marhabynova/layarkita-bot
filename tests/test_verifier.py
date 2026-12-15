"""Unit tests for Shopee affiliate product name verification."""

from app.services.verifier import verify_product_name


def test_exact_and_partial_match() -> None:
    product = "Goojodoq Kipas Angin Mini Portable High Speed 4000mAh"
    assert verify_product_name(product, product)
    assert verify_product_name("kipas angin mini portable", product)
    assert verify_product_name("goojodoq kipas mini", product)


def test_typo_tolerance() -> None:
    product = "TWS Bluetooth Earphone M10 Waterproof"
    assert verify_product_name("tws bluetoth earpone m10", product)


def test_keyword_matching() -> None:
    product = "Baseus Powerbank 20000mAh Fast Charging 22.5W"
    assert verify_product_name("powerbank baseus", product, keywords="baseus,powerbank,20000mah")


def test_rejects_short_or_unrelated_input() -> None:
    product = "Goojodoq Kipas Angin Mini Portable High Speed 4000mAh"
    assert not verify_product_name("", product)
    assert not verify_product_name("abc", product)
    assert not verify_product_name("sepatu lari pria murah", product)
    assert not verify_product_name("asdfghjkl", product)
