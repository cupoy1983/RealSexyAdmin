from app.plugin.module_product.capture.batch_candidates import parse_links


def test_parse_links_keeps_first_offer_and_reports_invalid_line_numbers():
    urls, invalid, duplicates = parse_links(
        "https://detail.1688.com/offer/123.html?tracking=1\n"
        "https://m.1688.com/offer/123.html\n\n"
        "https://other.example/offer/123.html\n"
        "https://detail.1688.com/offer/456.html"
    )
    assert urls == [
        "https://detail.1688.com/offer/123.html",
        "https://detail.1688.com/offer/456.html",
    ]
    assert invalid == [4]
    assert duplicates == 1


def test_preflight_filters_unavailable_before_checking_cost_and_keeps_source_immutable():
    from app.plugin.module_product.capture.batch_review import prepare

    snapshot = {"title": "Fixture", "sku": {"variants": [
        {"source_sku_id": "A", "available_quantity_raw": 0},
        {"source_sku_id": "B", "available_quantity_raw": None},
        {"source_sku_id": "C", "available_quantity_raw": "5", "price": 2},
        {"source_sku_id": "D", "available_quantity_raw": "1", "price": 3},
    ]}}
    row = {"state": "ready", "result": snapshot, "patch": {"category_code": "TEST", "sku_edits": {
        "id:C": {"name": "Edited"},
        "id:D": {"excluded": True},
    }}}
    _, category, prepared = prepare(row, {"TEST"})
    assert category == "TEST"
    assert [(sku["source_sku_id"], sku["library_name"]) for sku in prepared["sku"]["variants"]] == [("C", "Edited")]
    assert len(snapshot["sku"]["variants"]) == 4
