import math
import threading
from datetime import datetime, timedelta

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from typing import List, Optional
from pydantic import BaseModel, Field
from mock_data import inventory_items, orders, demand_forecasts, backlog_items, spending_summary, monthly_spending, category_spending, recent_transactions, purchase_orders

app = FastAPI(title="Factory Inventory Management System")

# Quarter mapping for date filtering
QUARTER_MAP = {
    'Q1-2025': ['2025-01', '2025-02', '2025-03'],
    'Q2-2025': ['2025-04', '2025-05', '2025-06'],
    'Q3-2025': ['2025-07', '2025-08', '2025-09'],
    'Q4-2025': ['2025-10', '2025-11', '2025-12']
}

def filter_by_month(items: list, month: Optional[str]) -> list:
    """Filter items by month/quarter based on order_date field"""
    if not month or month == 'all':
        return items

    if month.startswith('Q'):
        # Handle quarters
        if month in QUARTER_MAP:
            months = QUARTER_MAP[month]
            return [item for item in items if any(m in item.get('order_date', '') for m in months)]
    else:
        # Direct month match
        return [item for item in items if month in item.get('order_date', '')]

    return items

def apply_filters(items: list, warehouse: Optional[str] = None, category: Optional[str] = None,
                 status: Optional[str] = None) -> list:
    """Apply common filters to a list of items"""
    filtered = items

    if warehouse and warehouse != 'all':
        filtered = [item for item in filtered if item.get('warehouse') == warehouse]

    if category and category != 'all':
        filtered = [item for item in filtered if item.get('category', '').lower() == category.lower()]

    if status and status != 'all':
        filtered = [item for item in filtered if item.get('status', '').lower() == status.lower()]

    return filtered

@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    """Same 422 body as FastAPI's default, but safe when the bad input is NaN/inf.

    FastAPI echoes the rejected input back in the error; a NaN budget would then
    crash JSON encoding and turn a clean 422 into a 500. Stringify those values.
    """
    errors = []
    for error in exc.errors():
        value = error.get('input')
        if isinstance(value, float) and not math.isfinite(value):
            error = {**error, 'input': str(value)}
        errors.append(error)
    return JSONResponse(status_code=422, content={'detail': jsonable_encoder(errors)})

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Data models
class InventoryItem(BaseModel):
    id: str
    sku: str
    name: str
    category: str
    warehouse: str
    quantity_on_hand: int
    reorder_point: int
    unit_cost: float
    location: str
    last_updated: str

class Order(BaseModel):
    id: str
    order_number: str
    customer: str
    items: List[dict]
    status: str
    order_date: str
    expected_delivery: str
    total_value: float
    actual_delivery: Optional[str] = None
    warehouse: Optional[str] = None
    category: Optional[str] = None

class DemandForecast(BaseModel):
    id: str
    item_sku: str
    item_name: str
    current_demand: int
    forecasted_demand: int
    trend: str
    period: str
    unit_cost: float
    lead_time_days: int

class BacklogItem(BaseModel):
    id: str
    order_id: str
    item_sku: str
    item_name: str
    quantity_needed: int
    quantity_available: int
    days_delayed: int
    priority: str
    has_purchase_order: Optional[bool] = False
    purchase_order_id: Optional[str] = None

class PurchaseOrder(BaseModel):
    id: str
    backlog_item_id: str
    supplier_name: str
    quantity: int
    unit_cost: float
    expected_delivery_date: str
    status: str
    created_date: str
    notes: Optional[str] = None

class CreatePurchaseOrderRequest(BaseModel):
    backlog_item_id: str
    supplier_name: str = Field(min_length=1)
    quantity: int = Field(gt=0)
    unit_cost: float = Field(gt=0, allow_inf_nan=False)
    expected_delivery_date: str
    notes: Optional[str] = None

class Task(BaseModel):
    # Field names match the client's mock tasks (camelCase dueDate) so both
    # kinds can be rendered by the same TasksModal.
    id: str
    title: str
    priority: str
    dueDate: str
    status: str

class CreateTaskRequest(BaseModel):
    title: str = Field(min_length=1)
    priority: str = 'medium'
    dueDate: str

class RestockRecommendation(BaseModel):
    sku: str
    name: str
    trend: str
    shortfall: int
    quantity: int
    unit_cost: float
    line_total: float
    lead_time_days: int

class RestockRecommendationsResponse(BaseModel):
    budget: float
    max_budget: float
    total_cost: float
    recommendations: List[RestockRecommendation]

class RestockOrderItemRequest(BaseModel):
    sku: str
    quantity: int

class CreateRestockOrderRequest(BaseModel):
    # NaN would slip past every comparison (total > NaN is always False), so reject it.
    budget: float = Field(ge=0, allow_inf_nan=False)
    items: List[RestockOrderItemRequest]

class RestockOrderItem(BaseModel):
    sku: str
    name: str
    quantity: int
    unit_cost: float
    line_total: float
    lead_time_days: int

class RestockOrder(BaseModel):
    id: str
    created_date: str
    items: List[RestockOrderItem]
    total_cost: float
    budget: float
    lead_time_days: int
    expected_delivery: str
    status: str

# Submitted restocking orders live only in memory, like the rest of the app's
# data: they are lost when the server restarts.
restock_orders: List[dict] = []
# Sync endpoints run in a threadpool; the lock keeps order IDs unique under concurrent POSTs.
restock_orders_lock = threading.Lock()

# Lower rank = restocked first. Rising demand is the most urgent to cover.
TREND_PRIORITY = {'increasing': 0, 'stable': 1, 'decreasing': 2}

def restock_shortfall(forecast: dict) -> int:
    """Units needed to cover the forecast: forecasted minus current demand, never negative."""
    return max(0, forecast['forecasted_demand'] - forecast['current_demand'])

def to_cents(amount: float) -> int:
    """Convert dollars to whole cents. round(..., 6) first so 0.29 * 100 (28.999...) gives 29."""
    return math.floor(round(amount * 100, 6))

def recommend_restock(budget: float) -> List[dict]:
    """Pick forecast items to restock within the budget, greedily by priority."""
    candidates = [f for f in demand_forecasts if restock_shortfall(f) > 0]
    # Sort by trend priority first, then by the largest shortfall, so the budget
    # goes to the items whose demand is growing and that are furthest behind.
    candidates.sort(key=lambda f: (TREND_PRIORITY.get(f['trend'], len(TREND_PRIORITY)),
                                   -restock_shortfall(f)))

    recommendations = []
    # Track money in whole cents: repeated float subtraction can leave the budget a
    # hair under an exact cost (e.g. 37.979999 instead of 37.98) and drop a unit.
    remaining_cents = to_cents(budget)
    for forecast in candidates:
        shortfall = restock_shortfall(forecast)
        unit_cost = forecast['unit_cost']
        unit_cents = round(unit_cost * 100)
        if unit_cents <= 0:
            continue  # bad data: a free item would divide by zero below
        # Take the full shortfall if it fits; otherwise buy as many whole units as
        # the remaining budget allows. Later, cheaper items can still fit after a
        # partial one, so keep going instead of stopping at the first miss.
        quantity = min(shortfall, remaining_cents // unit_cents)
        if quantity <= 0:
            continue
        remaining_cents -= quantity * unit_cents
        line_total = round(quantity * unit_cost, 2)
        recommendations.append({
            'sku': forecast['item_sku'],
            'name': forecast['item_name'],
            'trend': forecast['trend'],
            'shortfall': shortfall,
            'quantity': quantity,
            'unit_cost': unit_cost,
            'line_total': line_total,
            'lead_time_days': forecast['lead_time_days'],
        })
    return recommendations

# API endpoints
@app.get("/")
def root():
    return {"message": "Factory Inventory Management System API", "version": "1.0.0"}

@app.get("/api/inventory", response_model=List[InventoryItem])
def get_inventory(
    warehouse: Optional[str] = None,
    category: Optional[str] = None
):
    """Get all inventory items with optional filtering"""
    return apply_filters(inventory_items, warehouse, category)

@app.get("/api/inventory/{item_id}", response_model=InventoryItem)
def get_inventory_item(item_id: str):
    """Get a specific inventory item"""
    item = next((item for item in inventory_items if item["id"] == item_id), None)
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")
    return item

@app.get("/api/orders", response_model=List[Order])
def get_orders(
    warehouse: Optional[str] = None,
    category: Optional[str] = None,
    status: Optional[str] = None,
    month: Optional[str] = None
):
    """Get all orders with optional filtering"""
    filtered_orders = apply_filters(orders, warehouse, category, status)
    filtered_orders = filter_by_month(filtered_orders, month)
    return filtered_orders

@app.get("/api/orders/{order_id}", response_model=Order)
def get_order(order_id: str):
    """Get a specific order"""
    order = next((order for order in orders if order["id"] == order_id), None)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    return order

@app.get("/api/demand", response_model=List[DemandForecast])
def get_demand_forecasts():
    """Get demand forecasts"""
    return demand_forecasts

@app.get("/api/restocking/recommendations", response_model=RestockRecommendationsResponse)
def get_restock_recommendations(budget: float = Query(0, ge=0, allow_inf_nan=False)):
    """Recommend forecast items to restock within the given budget"""
    recommendations = recommend_restock(budget)
    # max_budget is what covering every shortfall would cost; the UI uses it as the slider maximum.
    max_budget = round(sum(restock_shortfall(f) * f['unit_cost'] for f in demand_forecasts), 2)
    return {
        'budget': budget,
        'max_budget': max_budget,
        'total_cost': round(sum(r['line_total'] for r in recommendations), 2),
        'recommendations': recommendations,
    }

@app.get("/api/restocking/orders", response_model=List[RestockOrder])
def get_restock_orders():
    """Get submitted restocking orders, newest first"""
    return list(reversed(restock_orders))

@app.post("/api/restocking/orders", response_model=RestockOrder, status_code=201)
def create_restock_order(request: CreateRestockOrderRequest):
    """Submit a restocking order"""
    if not request.items:
        raise HTTPException(status_code=400, detail="Order must contain at least one item")

    forecasts_by_sku = {f['item_sku']: f for f in demand_forecasts}
    skus = [requested.sku for requested in request.items]
    if len(skus) != len(set(skus)):
        raise HTTPException(status_code=400, detail="Each SKU may appear only once per order")

    items = []
    for requested in request.items:
        forecast = forecasts_by_sku.get(requested.sku)
        if forecast is None:
            raise HTTPException(status_code=400, detail=f"Unknown SKU: {requested.sku}")
        if requested.quantity <= 0:
            raise HTTPException(status_code=400, detail=f"Quantity must be positive for {requested.sku}")
        # Restocking only covers the forecast gap; ordering beyond it isn't a restock.
        if requested.quantity > restock_shortfall(forecast):
            raise HTTPException(status_code=400,
                                detail=f"Quantity for {requested.sku} exceeds its shortfall of {restock_shortfall(forecast)}")
        # Prices and lead times come from the server's data, never from the client.
        items.append({
            'sku': requested.sku,
            'name': forecast['item_name'],
            'quantity': requested.quantity,
            'unit_cost': forecast['unit_cost'],
            'line_total': round(requested.quantity * forecast['unit_cost'], 2),
            'lead_time_days': forecast['lead_time_days'],
        })

    total_cost = round(sum(item['line_total'] for item in items), 2)
    # Compare in cents, the same way the recommender spends the budget, so an order
    # built from a recommendation can't fail on float rounding.
    if sum(item['quantity'] * round(item['unit_cost'] * 100) for item in items) > to_cents(request.budget):
        raise HTTPException(status_code=400, detail="Order total exceeds the budget")

    # The order arrives when its slowest item does.
    lead_time_days = max(item['lead_time_days'] for item in items)
    created = datetime.now().replace(microsecond=0)
    with restock_orders_lock:
        order = {
            'id': f"RST-{len(restock_orders) + 1:04d}",
            'created_date': created.isoformat(),
            'items': items,
            'total_cost': total_cost,
            'budget': request.budget,
            'lead_time_days': lead_time_days,
            'expected_delivery': (created + timedelta(days=lead_time_days)).isoformat(),
            'status': 'Submitted',
        }
        restock_orders.append(order)
    return order

@app.get("/api/backlog", response_model=List[BacklogItem])
def get_backlog():
    """Get backlog items with purchase order status"""
    # Add has_purchase_order flag to each backlog item
    result = []
    for item in backlog_items:
        item_dict = dict(item)
        # Check if this backlog item has a purchase order
        po = next((po for po in purchase_orders if po["backlog_item_id"] == item["id"]), None)
        item_dict["has_purchase_order"] = po is not None
        # The dashboard switches "Create PO" to "View PO" based on this id.
        item_dict["purchase_order_id"] = po["id"] if po else None
        result.append(item_dict)
    return result

TASK_PRIORITIES = {'high', 'medium', 'low'}
# In-memory, like restock_orders: tasks created through the API are lost on restart.
tasks: List[dict] = []
tasks_lock = threading.Lock()
task_counter = 0
purchase_orders_lock = threading.Lock()

def parse_iso_date(value: str, field: str) -> None:
    try:
        datetime.fromisoformat(value)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{field} must be an ISO date (YYYY-MM-DD)")

@app.get("/api/tasks", response_model=List[Task])
def get_tasks():
    """Get tasks created through the API, newest first"""
    return list(reversed(tasks))

@app.post("/api/tasks", response_model=Task, status_code=201)
def create_task(request: CreateTaskRequest):
    """Create a task"""
    global task_counter
    title = request.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="Title is required")
    priority = request.priority.lower()
    if priority not in TASK_PRIORITIES:
        raise HTTPException(status_code=400, detail="Priority must be high, medium or low")
    parse_iso_date(request.dueDate, "dueDate")
    with tasks_lock:
        task_counter += 1
        # String ids with a prefix never collide with the client's numeric mock task ids.
        task = {'id': f"task-{task_counter}", 'title': title, 'priority': priority,
                'dueDate': request.dueDate, 'status': 'pending'}
        tasks.append(task)
    return task

def find_task(task_id: str) -> dict:
    task = next((t for t in tasks if t['id'] == task_id), None)
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return task

@app.patch("/api/tasks/{task_id}", response_model=Task)
def toggle_task(task_id: str):
    """Toggle a task between pending and completed"""
    with tasks_lock:
        task = find_task(task_id)
        task['status'] = 'completed' if task['status'] == 'pending' else 'pending'
        return task

@app.delete("/api/tasks/{task_id}")
def delete_task(task_id: str):
    """Delete a task"""
    with tasks_lock:
        tasks.remove(find_task(task_id))
    return {"message": "Task deleted", "id": task_id}

@app.post("/api/purchase-orders", response_model=PurchaseOrder, status_code=201)
def create_purchase_order(request: CreatePurchaseOrderRequest):
    """Create a purchase order for a backlog item (one per backlog item)"""
    if not any(b["id"] == request.backlog_item_id for b in backlog_items):
        raise HTTPException(status_code=404, detail="Backlog item not found")
    supplier = request.supplier_name.strip()
    if not supplier:
        raise HTTPException(status_code=400, detail="Supplier name is required")
    parse_iso_date(request.expected_delivery_date, "expected_delivery_date")
    with purchase_orders_lock:
        if any(po["backlog_item_id"] == request.backlog_item_id for po in purchase_orders):
            raise HTTPException(status_code=409, detail="A purchase order already exists for this backlog item")
        po = {
            'id': f"PO-{len(purchase_orders) + 1:04d}",
            'backlog_item_id': request.backlog_item_id,
            'supplier_name': supplier,
            'quantity': request.quantity,
            'unit_cost': request.unit_cost,
            'expected_delivery_date': request.expected_delivery_date,
            'status': 'Pending',
            'created_date': datetime.now().replace(microsecond=0).isoformat(),
            'notes': request.notes,
        }
        purchase_orders.append(po)
    return po

@app.get("/api/purchase-orders/{backlog_item_id}", response_model=PurchaseOrder)
def get_purchase_order_by_backlog_item(backlog_item_id: str):
    """Get the purchase order created for a backlog item"""
    po = next((po for po in purchase_orders if po["backlog_item_id"] == backlog_item_id), None)
    if po is None:
        raise HTTPException(status_code=404, detail="Purchase order not found")
    return po

@app.get("/api/dashboard/summary")
def get_dashboard_summary(
    warehouse: Optional[str] = None,
    category: Optional[str] = None,
    status: Optional[str] = None,
    month: Optional[str] = None
):
    """Get summary statistics for dashboard with optional filtering"""
    # Filter inventory
    filtered_inventory = apply_filters(inventory_items, warehouse, category)

    # Filter orders
    filtered_orders = apply_filters(orders, warehouse, category, status)
    filtered_orders = filter_by_month(filtered_orders, month)

    total_inventory_value = sum(item["quantity_on_hand"] * item["unit_cost"] for item in filtered_inventory)
    low_stock_items = len([item for item in filtered_inventory if item["quantity_on_hand"] <= item["reorder_point"]])
    pending_orders = len([order for order in filtered_orders if order["status"] in ["Processing", "Backordered"]])
    total_backlog_items = len(backlog_items)

    return {
        "total_inventory_value": round(total_inventory_value, 2),
        "low_stock_items": low_stock_items,
        "pending_orders": pending_orders,
        "total_backlog_items": total_backlog_items,
        "total_orders_value": sum(order["total_value"] for order in filtered_orders)
    }

@app.get("/api/spending/summary")
def get_spending_summary():
    """Get spending summary statistics"""
    return spending_summary

@app.get("/api/spending/monthly")
def get_monthly_spending():
    """Get monthly spending breakdown"""
    return monthly_spending

@app.get("/api/spending/categories")
def get_category_spending():
    """Get spending by category"""
    return category_spending

@app.get("/api/spending/transactions")
def get_recent_transactions():
    """Get recent transactions"""
    return recent_transactions

@app.get("/api/reports/quarterly")
def get_quarterly_reports():
    """Get quarterly performance reports"""
    # Calculate quarterly statistics from orders
    quarters = {}

    for order in orders:
        order_date = order.get('order_date', '')
        # Determine quarter
        if '2025-01' in order_date or '2025-02' in order_date or '2025-03' in order_date:
            quarter = 'Q1-2025'
        elif '2025-04' in order_date or '2025-05' in order_date or '2025-06' in order_date:
            quarter = 'Q2-2025'
        elif '2025-07' in order_date or '2025-08' in order_date or '2025-09' in order_date:
            quarter = 'Q3-2025'
        elif '2025-10' in order_date or '2025-11' in order_date or '2025-12' in order_date:
            quarter = 'Q4-2025'
        else:
            continue

        if quarter not in quarters:
            quarters[quarter] = {
                'quarter': quarter,
                'total_orders': 0,
                'total_revenue': 0,
                'delivered_orders': 0,
                'avg_order_value': 0
            }

        quarters[quarter]['total_orders'] += 1
        quarters[quarter]['total_revenue'] += order.get('total_value', 0)
        if order.get('status') == 'Delivered':
            quarters[quarter]['delivered_orders'] += 1

    # Calculate averages and fulfillment rate
    result = []
    for q, data in quarters.items():
        if data['total_orders'] > 0:
            data['avg_order_value'] = round(data['total_revenue'] / data['total_orders'], 2)
            data['fulfillment_rate'] = round((data['delivered_orders'] / data['total_orders']) * 100, 1)
        result.append(data)

    # Sort by quarter
    result.sort(key=lambda x: x['quarter'])
    return result

@app.get("/api/reports/monthly-trends")
def get_monthly_trends():
    """Get month-over-month trends"""
    months = {}

    for order in orders:
        order_date = order.get('order_date', '')
        if not order_date:
            continue

        # Extract month (format: YYYY-MM-DD)
        month = order_date[:7]  # Gets YYYY-MM

        if month not in months:
            months[month] = {
                'month': month,
                'order_count': 0,
                'revenue': 0,
                'delivered_count': 0
            }

        months[month]['order_count'] += 1
        months[month]['revenue'] += order.get('total_value', 0)
        if order.get('status') == 'Delivered':
            months[month]['delivered_count'] += 1

    # Convert to list and sort
    result = list(months.values())
    result.sort(key=lambda x: x['month'])
    return result

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8001)
