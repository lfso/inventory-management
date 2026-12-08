"""
Tests for restocking API endpoints (recommendations and submitted orders).
"""
from datetime import datetime, timedelta

import pytest

import main

TREND_RANK = {"increasing": 0, "stable": 1, "decreasing": 2}


@pytest.fixture(autouse=True)
def clear_restock_orders():
    """Submitted orders live in a module-level list; reset it so tests stay independent."""
    main.restock_orders.clear()
    yield
    main.restock_orders.clear()


def get_forecasts(client):
    return {f["item_sku"]: f for f in client.get("/api/demand").json()}


def get_recommendations(client, budget):
    response = client.get(f"/api/restocking/recommendations?budget={budget}")
    assert response.status_code == 200
    return response.json()


class TestRestockRecommendations:
    """Test suite for the restocking recommendations endpoint."""

    def test_get_recommendations_structure(self, client):
        """Test the response shape for a mid-range budget."""
        data = get_recommendations(client, 2000)

        assert data["budget"] == 2000
        assert isinstance(data["max_budget"], (int, float))
        assert isinstance(data["recommendations"], list)
        assert len(data["recommendations"]) > 0

        for rec in data["recommendations"]:
            for field in ["sku", "name", "trend", "shortfall", "quantity",
                          "unit_cost", "line_total", "lead_time_days"]:
                assert field in rec
            assert isinstance(rec["quantity"], int)
            assert 0 < rec["quantity"] <= rec["shortfall"]
            assert abs(rec["line_total"] - rec["quantity"] * rec["unit_cost"]) < 0.01

    def test_recommendations_stay_within_budget(self, client):
        """Test that the recommended total never exceeds the budget."""
        for budget in [50, 500, 1234.56, 3000]:
            data = get_recommendations(client, budget)
            total = sum(r["line_total"] for r in data["recommendations"])
            assert total <= budget + 0.001
            assert abs(data["total_cost"] - total) < 0.01

    def test_zero_budget_returns_no_recommendations(self, client):
        """Test that a zero budget recommends nothing."""
        data = get_recommendations(client, 0)
        assert data["recommendations"] == []
        assert data["total_cost"] == 0

    def test_negative_budget_is_rejected(self, client):
        """Test that a negative budget fails validation."""
        response = client.get("/api/restocking/recommendations?budget=-1")
        assert response.status_code == 422

    def test_max_budget_calculation(self, client):
        """Test that max_budget is the cost of covering every shortfall."""
        forecasts = get_forecasts(client).values()
        expected = sum(
            max(0, f["forecasted_demand"] - f["current_demand"]) * f["unit_cost"]
            for f in forecasts
        )
        data = get_recommendations(client, 0)
        assert abs(data["max_budget"] - expected) < 0.01

    def test_max_budget_covers_every_shortfall(self, client):
        """Test that spending exactly max_budget restocks every full shortfall."""
        max_budget = get_recommendations(client, 0)["max_budget"]
        data = get_recommendations(client, max_budget)

        forecasts = get_forecasts(client).values()
        short_skus = {f["item_sku"] for f in forecasts
                      if f["forecasted_demand"] > f["current_demand"]}

        assert {r["sku"] for r in data["recommendations"]} == short_skus
        for rec in data["recommendations"]:
            assert rec["quantity"] == rec["shortfall"]

    def test_items_without_shortfall_are_excluded(self, client):
        """Test that items with falling demand (no shortfall) are never recommended."""
        max_budget = get_recommendations(client, 0)["max_budget"]
        data = get_recommendations(client, max_budget * 10)
        skus = [r["sku"] for r in data["recommendations"]]
        assert "MTR-304" not in skus  # decreasing trend: forecast < current

    def test_recommendations_priority_order(self, client):
        """Test that items are ordered by trend priority, then largest shortfall."""
        max_budget = get_recommendations(client, 0)["max_budget"]
        recs = get_recommendations(client, max_budget)["recommendations"]

        keys = [(TREND_RANK[r["trend"]], -r["shortfall"]) for r in recs]
        assert keys == sorted(keys)
        assert recs[0]["trend"] == "increasing"

    def test_partial_quantity_for_last_affordable_item(self, client):
        """Test that the budget buys a partial quantity when a full shortfall doesn't fit."""
        recs = get_recommendations(client, 0)
        top = get_recommendations(client, recs["max_budget"])["recommendations"][0]
        full_cost = top["shortfall"] * top["unit_cost"]

        # Enough for the top item's full shortfall minus a few units.
        budget = full_cost - 3 * top["unit_cost"]
        data = get_recommendations(client, budget)
        first = data["recommendations"][0]

        assert first["sku"] == top["sku"]
        assert first["quantity"] == top["shortfall"] - 3


class TestRestockOrders:
    """Test suite for submitting and listing restocking orders."""

    def test_no_orders_initially(self, client):
        """Test that the order list starts empty."""
        response = client.get("/api/restocking/orders")
        assert response.status_code == 200
        assert response.json() == []

    def test_create_restock_order(self, client):
        """Test submitting an order: pricing, totals and lead time come from the server."""
        forecasts = get_forecasts(client)
        payload = {
            "budget": 2500,
            "items": [
                {"sku": "WDG-001", "quantity": 100},
                {"sku": "CTL-330", "quantity": 1},
            ],
        }
        before = datetime.now().replace(microsecond=0)
        response = client.post("/api/restocking/orders", json=payload)
        assert response.status_code == 201

        order = response.json()
        assert order["id"] == "RST-0001"
        assert order["status"] == "Submitted"
        assert order["budget"] == 2500
        assert len(order["items"]) == 2

        expected_total = sum(
            i["quantity"] * forecasts[i["sku"]]["unit_cost"] for i in payload["items"]
        )
        assert abs(order["total_cost"] - expected_total) < 0.01

        # Order lead time is the slowest item's lead time.
        expected_lead = max(forecasts[i["sku"]]["lead_time_days"] for i in payload["items"])
        assert order["lead_time_days"] == expected_lead

        created = datetime.fromisoformat(order["created_date"])
        expected_delivery = datetime.fromisoformat(order["expected_delivery"])
        assert created >= before
        assert expected_delivery - created == timedelta(days=expected_lead)

    def test_created_order_appears_in_list(self, client):
        """Test that submitted orders are listed newest first."""
        client.post("/api/restocking/orders",
                    json={"budget": 100, "items": [{"sku": "GSK-203", "quantity": 10}]})
        client.post("/api/restocking/orders",
                    json={"budget": 100, "items": [{"sku": "FLT-405", "quantity": 5}]})

        orders = client.get("/api/restocking/orders").json()
        assert [o["id"] for o in orders] == ["RST-0002", "RST-0001"]

    def test_order_over_budget_is_rejected(self, client):
        """Test that an order whose total exceeds the budget is rejected."""
        response = client.post("/api/restocking/orders",
                               json={"budget": 10, "items": [{"sku": "WDG-001", "quantity": 150}]})
        assert response.status_code == 400
        assert "budget" in response.json()["detail"].lower()
        assert client.get("/api/restocking/orders").json() == []

    def test_order_with_unknown_sku_is_rejected(self, client):
        """Test that an order with an SKU not in the forecasts is rejected."""
        response = client.post("/api/restocking/orders",
                               json={"budget": 1000, "items": [{"sku": "NOPE-999", "quantity": 1}]})
        assert response.status_code == 400
        assert "NOPE-999" in response.json()["detail"]

    def test_empty_order_is_rejected(self, client):
        """Test that an order with no items is rejected."""
        response = client.post("/api/restocking/orders", json={"budget": 1000, "items": []})
        assert response.status_code == 400

    def test_order_with_non_positive_quantity_is_rejected(self, client):
        """Test that zero or negative quantities are rejected."""
        for quantity in [0, -5]:
            response = client.post(
                "/api/restocking/orders",
                json={"budget": 1000, "items": [{"sku": "WDG-001", "quantity": quantity}]},
            )
            assert response.status_code == 400

    def test_client_cannot_override_price(self, client):
        """Test that extra fields like unit_cost in the request are ignored."""
        response = client.post(
            "/api/restocking/orders",
            json={"budget": 1000, "items": [{"sku": "WDG-001", "quantity": 10, "unit_cost": 0.01}]},
        )
        assert response.status_code == 201
        forecasts = get_forecasts(client)
        assert response.json()["items"][0]["unit_cost"] == forecasts["WDG-001"]["unit_cost"]

    def test_order_with_duplicate_sku_is_rejected(self, client):
        """Test that the same SKU cannot appear twice in one order."""
        response = client.post(
            "/api/restocking/orders",
            json={"budget": 1000, "items": [{"sku": "GSK-203", "quantity": 1},
                                            {"sku": "GSK-203", "quantity": 2}]},
        )
        assert response.status_code == 400
        assert "once" in response.json()["detail"].lower()

    def test_order_quantity_above_shortfall_is_rejected(self, client):
        """Test that ordering more than the forecast shortfall is rejected."""
        forecast = get_forecasts(client)["WDG-001"]
        shortfall = forecast["forecasted_demand"] - forecast["current_demand"]
        response = client.post(
            "/api/restocking/orders",
            json={"budget": 1e6, "items": [{"sku": "WDG-001", "quantity": shortfall + 1}]},
        )
        assert response.status_code == 400
        assert "shortfall" in response.json()["detail"].lower()

    def test_order_with_nan_budget_is_rejected(self, client):
        """Test that a NaN budget is rejected and no order is stored."""
        response = client.post(
            "/api/restocking/orders",
            content='{"budget": NaN, "items": [{"sku": "WDG-001", "quantity": 1}]}',
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 422
        assert client.get("/api/restocking/orders").json() == []

    def test_order_matching_max_budget_recommendation_is_accepted(self, client):
        """Test that ordering exactly what max_budget recommends passes the budget check."""
        max_budget = get_recommendations(client, 0)["max_budget"]
        recs = get_recommendations(client, max_budget)["recommendations"]
        response = client.post(
            "/api/restocking/orders",
            json={"budget": max_budget,
                  "items": [{"sku": r["sku"], "quantity": r["quantity"]} for r in recs]},
        )
        assert response.status_code == 201


class TestRestockRecommendationsValidation:
    """Test suite for invalid recommendation budgets."""

    @pytest.mark.parametrize("budget", ["inf", "nan"])
    def test_non_finite_budget_is_rejected(self, client, budget):
        """Test that inf and NaN budgets fail validation instead of crashing."""
        response = client.get(f"/api/restocking/recommendations?budget={budget}")
        assert response.status_code == 422
