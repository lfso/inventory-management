"""
Tests for task and purchase order API endpoints.
"""
import pytest

import main


@pytest.fixture(autouse=True)
def reset_state():
    """Tasks and purchase orders live in module-level lists; reset them between tests."""
    saved_pos = list(main.purchase_orders)
    main.tasks.clear()
    main.task_counter = 0
    main.purchase_orders.clear()
    yield
    main.tasks.clear()
    main.task_counter = 0
    main.purchase_orders[:] = saved_pos


def valid_task(**overrides):
    task = {"title": "Check stock", "priority": "high", "dueDate": "2026-12-20"}
    task.update(overrides)
    return task


def valid_po(**overrides):
    po = {
        "backlog_item_id": "1",
        "supplier_name": "Acme Supply",
        "quantity": 350,
        "unit_cost": 8.75,
        "expected_delivery_date": "2026-12-20",
        "notes": "Rush",
    }
    po.update(overrides)
    return po


class TestTaskEndpoints:
    """Test suite for task endpoints."""

    def test_get_tasks_initially_empty(self, client):
        """Test that the task list starts empty."""
        response = client.get("/api/tasks")
        assert response.status_code == 200
        assert response.json() == []

    def test_create_task(self, client):
        """Test creating a task returns it with a pending status."""
        response = client.post("/api/tasks", json=valid_task())
        assert response.status_code == 201

        task = response.json()
        assert task["id"] == "task-1"
        assert task["title"] == "Check stock"
        assert task["priority"] == "high"
        assert task["dueDate"] == "2026-12-20"
        assert task["status"] == "pending"

    def test_tasks_listed_newest_first(self, client):
        """Test that created tasks are listed newest first."""
        client.post("/api/tasks", json=valid_task(title="First"))
        client.post("/api/tasks", json=valid_task(title="Second"))

        titles = [t["title"] for t in client.get("/api/tasks").json()]
        assert titles == ["Second", "First"]

    @pytest.mark.parametrize("overrides", [
        {"title": "   "},
        {"priority": "urgent"},
        {"dueDate": "not-a-date"},
    ])
    def test_create_invalid_task_is_rejected(self, client, overrides):
        """Test that blank titles, unknown priorities and bad dates are rejected."""
        response = client.post("/api/tasks", json=valid_task(**overrides))
        assert response.status_code == 400
        assert client.get("/api/tasks").json() == []

    def test_toggle_task(self, client):
        """Test that PATCH toggles a task between pending and completed."""
        task_id = client.post("/api/tasks", json=valid_task()).json()["id"]

        response = client.patch(f"/api/tasks/{task_id}")
        assert response.status_code == 200
        assert response.json()["status"] == "completed"

        response = client.patch(f"/api/tasks/{task_id}")
        assert response.json()["status"] == "pending"

    def test_delete_task(self, client):
        """Test deleting a task removes it from the list."""
        task_id = client.post("/api/tasks", json=valid_task()).json()["id"]

        response = client.delete(f"/api/tasks/{task_id}")
        assert response.status_code == 200
        assert client.get("/api/tasks").json() == []

    def test_task_ids_not_reused_after_delete(self, client):
        """Test that a deleted task's id is not handed out again."""
        first = client.post("/api/tasks", json=valid_task()).json()["id"]
        client.delete(f"/api/tasks/{first}")
        second = client.post("/api/tasks", json=valid_task()).json()["id"]
        assert second != first

    @pytest.mark.parametrize("method", ["patch", "delete"])
    def test_nonexistent_task(self, client, method):
        """Test toggling or deleting an unknown task returns 404."""
        response = getattr(client, method)("/api/tasks/task-999")
        assert response.status_code == 404
        assert "not found" in response.json()["detail"].lower()


class TestPurchaseOrderEndpoints:
    """Test suite for purchase order endpoints."""

    def test_create_purchase_order(self, client):
        """Test creating a purchase order for a backlog item."""
        response = client.post("/api/purchase-orders", json=valid_po())
        assert response.status_code == 201

        po = response.json()
        assert po["id"] == "PO-0001"
        assert po["backlog_item_id"] == "1"
        assert po["supplier_name"] == "Acme Supply"
        assert po["quantity"] == 350
        assert po["unit_cost"] == 8.75
        assert po["status"] == "Pending"
        assert "T" in po["created_date"]

    def test_get_purchase_order_by_backlog_item(self, client):
        """Test fetching the purchase order created for a backlog item."""
        created = client.post("/api/purchase-orders", json=valid_po()).json()

        response = client.get("/api/purchase-orders/1")
        assert response.status_code == 200
        assert response.json() == created

    def test_get_nonexistent_purchase_order(self, client):
        """Test that a backlog item without a purchase order returns 404."""
        response = client.get("/api/purchase-orders/1")
        assert response.status_code == 404
        assert "not found" in response.json()["detail"].lower()

    def test_backlog_reflects_purchase_order(self, client):
        """Test that the backlog marks the item and exposes the purchase order id."""
        before = {b["id"]: b for b in client.get("/api/backlog").json()}
        assert before["1"]["has_purchase_order"] is False
        assert before["1"]["purchase_order_id"] is None

        po_id = client.post("/api/purchase-orders", json=valid_po()).json()["id"]

        after = {b["id"]: b for b in client.get("/api/backlog").json()}
        assert after["1"]["has_purchase_order"] is True
        assert after["1"]["purchase_order_id"] == po_id
        assert after["2"]["purchase_order_id"] is None

    def test_duplicate_purchase_order_is_rejected(self, client):
        """Test that a backlog item can only have one purchase order."""
        client.post("/api/purchase-orders", json=valid_po())
        response = client.post("/api/purchase-orders", json=valid_po())
        assert response.status_code == 409
        assert len(main.purchase_orders) == 1

    def test_unknown_backlog_item_is_rejected(self, client):
        """Test that a purchase order for an unknown backlog item returns 404."""
        response = client.post("/api/purchase-orders", json=valid_po(backlog_item_id="999"))
        assert response.status_code == 404

    @pytest.mark.parametrize("overrides,status", [
        ({"supplier_name": "   "}, 400),
        ({"expected_delivery_date": "soon"}, 400),
        ({"quantity": 0}, 422),
        ({"unit_cost": -1}, 422),
    ])
    def test_invalid_purchase_order_is_rejected(self, client, overrides, status):
        """Test that invalid purchase order fields are rejected and nothing is stored."""
        response = client.post("/api/purchase-orders", json=valid_po(**overrides))
        assert response.status_code == status
        assert main.purchase_orders == []
