from flask import Flask, render_template, request, redirect, url_for, jsonify, Response
import sqlite3
from datetime import date, timedelta, datetime
import os
import urllib.request
import urllib.parse
import json
import csv
import io

app = Flask(__name__)
DB_PATH = os.path.join(os.path.dirname(__file__), "inventory.db")

# Common INN (international generic name, used in Pakistan/UK) -> USAN (US name used by FDA/openFDA)
# openFDA only recognizes the US name, so we translate before searching.
GENERIC_NAME_SYNONYMS = {
    "paracetamol": "acetaminophen",
    "salbutamol": "albuterol",
    "adrenaline": "epinephrine",
    "noradrenaline": "norepinephrine",
    "frusemide": "furosemide",
    "furosemide": "furosemide",
    "diclofenac sodium": "diclofenac",
    "chlorpheniramine maleate": "chlorpheniramine",
    "promethazine hydrochloride": "promethazine",
    "amoxicillin trihydrate": "amoxicillin",
    "metronidazole benzoate": "metronidazole",
    "diazepam": "diazepam",
    "loratadine": "loratadine",
    "cetirizine hydrochloride": "cetirizine",
    "domperidone maleate": "domperidone",
    "esomeprazole magnesium": "esomeprazole",
    "omeprazole": "omeprazole",
    "azithromycin dihydrate": "azithromycin",
    "ciprofloxacin hydrochloride": "ciprofloxacin",
    "levocetirizine dihydrochloride": "levocetirizine",
}


def lookup_openfda(drug_name):
    """
    Query openFDA's drug label endpoint for a generic/international drug name.
    Tries the name as given, a known INN->US synonym, and a fuzzy 'contains' search.
    Returns a dict of fields on success, or None if nothing was found
    (e.g. no internet access, or the name isn't in the US FDA database at all --
    this happens for many Pakistan-only local brand names).
    """
    if not drug_name:
        return None

    candidates = [drug_name.strip().lower()]
    synonym = GENERIC_NAME_SYNONYMS.get(drug_name.strip().lower())
    if synonym and synonym not in candidates:
        candidates.append(synonym)

    for candidate in candidates:
        q = urllib.parse.quote(candidate)
        urls = [
            f"https://api.fda.gov/drug/label.json?search=openfda.generic_name:%22{q}%22&limit=1",
            f"https://api.fda.gov/drug/label.json?search=openfda.substance_name:%22{q}%22&limit=1",
            f"https://api.fda.gov/drug/label.json?search=openfda.brand_name:%22{q}%22&limit=1",
        ]
        for url in urls:
            try:
                with urllib.request.urlopen(url, timeout=6) as resp:
                    data = json.loads(resp.read().decode())
                results = data.get("results")
                if results:
                    r = results[0]
                    def first(field):
                        val = r.get(field)
                        return val[0] if isinstance(val, list) and val else ""
                    return {
                        "matched_name": candidate,
                        "indication": first("indications_and_usage"),
                        "contraindication": first("contraindications") or first("warnings"),
                        "side_effects": first("adverse_reactions"),
                        "interactions_text": first("drug_interactions"),
                    }
            except Exception:
                continue  # no internet, timeout, or no match on this URL -- try the next
    return None


@app.route("/lookup_drug")
def lookup_drug():
    name = request.args.get("generic_name", "") or request.args.get("name", "")
    result = lookup_openfda(name)
    if result is None:
        return jsonify({"found": False})
    result["found"] = True
    return jsonify(result)


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS medicines (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            batch_number TEXT,
            quantity INTEGER NOT NULL DEFAULT 0,
            expiry_date TEXT,
            purchase_price REAL,
            selling_price REAL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sales (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            total REAL NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sale_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sale_id INTEGER NOT NULL,
            medicine_name TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            unit_price REAL NOT NULL,
            subtotal REAL NOT NULL,
            FOREIGN KEY (sale_id) REFERENCES sales(id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS interactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            drug_a TEXT NOT NULL,
            drug_b TEXT NOT NULL,
            severity TEXT NOT NULL DEFAULT 'Moderate',
            description TEXT
        )
    """)

    # Safe migrations for columns added after the original tables were created.
    # SQLite has no "ADD COLUMN IF NOT EXISTS", so check existing columns first.
    existing_med_cols = {row["name"] for row in conn.execute("PRAGMA table_info(medicines)")}
    for col in ("indication", "contraindication", "side_effects", "generic_name", "interactions_text"):
        if col not in existing_med_cols:
            conn.execute(f"ALTER TABLE medicines ADD COLUMN {col} TEXT")

    existing_item_cols = {row["name"] for row in conn.execute("PRAGMA table_info(sale_items)")}
    for col in ("indication", "contraindication", "side_effects"):
        if col not in existing_item_cols:
            conn.execute(f"ALTER TABLE sale_items ADD COLUMN {col} TEXT")
    # Snapshot of the medicine's purchase price at the moment it was sold, so profit
    # reports stay accurate even if purchase_price is edited later on the medicine record.
    if "purchase_price_at_sale" not in existing_item_cols:
        conn.execute("ALTER TABLE sale_items ADD COLUMN purchase_price_at_sale REAL")

    conn.commit()
    conn.close()


@app.route("/")
def index():
    query = request.args.get("q", "").strip()
    conn = get_db()
    if query:
        rows = conn.execute(
            "SELECT * FROM medicines WHERE name LIKE ? ORDER BY name",
            (f"%{query}%",)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM medicines ORDER BY name").fetchall()
    conn.close()

    today = date.today()
    soon = today + timedelta(days=30)

    medicines = []
    for r in rows:
        m = dict(r)
        expiry_flag = False
        low_stock_flag = False
        if m["expiry_date"]:
            try:
                exp = date.fromisoformat(m["expiry_date"])
                if exp <= soon:
                    expiry_flag = True
            except ValueError:
                pass
        if m["quantity"] is not None and m["quantity"] < 10:
            low_stock_flag = True
        m["expiry_flag"] = expiry_flag
        m["low_stock_flag"] = low_stock_flag
        medicines.append(m)

    return render_template("index.html", medicines=medicines, query=query)


@app.route("/add", methods=["GET", "POST"])
def add():
    if request.method == "POST":
        conn = get_db()
        conn.execute(
            """INSERT INTO medicines (name, batch_number, quantity, expiry_date, purchase_price, selling_price,
                                       generic_name, indication, contraindication, side_effects, interactions_text)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                request.form["name"].strip(),
                request.form.get("batch_number", "").strip(),
                int(request.form.get("quantity") or 0),
                request.form.get("expiry_date") or None,
                float(request.form.get("purchase_price") or 0),
                float(request.form.get("selling_price") or 0),
                request.form.get("generic_name", "").strip(),
                request.form.get("indication", "").strip(),
                request.form.get("contraindication", "").strip(),
                request.form.get("side_effects", "").strip(),
                request.form.get("interactions_text", "").strip(),
            ),
        )
        conn.commit()
        conn.close()
        return redirect(url_for("index"))
    return render_template("form.html", medicine=None, action="Add")


@app.route("/edit/<int:med_id>", methods=["GET", "POST"])
def edit(med_id):
    conn = get_db()
    if request.method == "POST":
        conn.execute(
            """UPDATE medicines
               SET name=?, batch_number=?, quantity=?, expiry_date=?, purchase_price=?, selling_price=?,
                   generic_name=?, indication=?, contraindication=?, side_effects=?, interactions_text=?
               WHERE id=?""",
            (
                request.form["name"].strip(),
                request.form.get("batch_number", "").strip(),
                int(request.form.get("quantity") or 0),
                request.form.get("expiry_date") or None,
                float(request.form.get("purchase_price") or 0),
                float(request.form.get("selling_price") or 0),
                request.form.get("generic_name", "").strip(),
                request.form.get("indication", "").strip(),
                request.form.get("contraindication", "").strip(),
                request.form.get("side_effects", "").strip(),
                request.form.get("interactions_text", "").strip(),
                med_id,
            ),
        )
        conn.commit()
        conn.close()
        return redirect(url_for("index"))

    medicine = conn.execute("SELECT * FROM medicines WHERE id=?", (med_id,)).fetchone()
    conn.close()
    if medicine is None:
        return redirect(url_for("index"))
    return render_template("form.html", medicine=medicine, action="Edit")


@app.route("/delete/<int:med_id>", methods=["POST"])
def delete(med_id):
    conn = get_db()
    conn.execute("DELETE FROM medicines WHERE id=?", (med_id,))
    conn.commit()
    conn.close()
    return redirect(url_for("index"))


@app.route("/interactions", methods=["GET", "POST"])
def interactions():
    conn = get_db()
    if request.method == "POST":
        drug_a = request.form.get("drug_a", "").strip()
        drug_b = request.form.get("drug_b", "").strip()
        severity = request.form.get("severity", "Moderate")
        description = request.form.get("description", "").strip()
        if drug_a and drug_b:
            conn.execute(
                "INSERT INTO interactions (drug_a, drug_b, severity, description) VALUES (?, ?, ?, ?)",
                (drug_a, drug_b, severity, description),
            )
            conn.commit()

    medicines = conn.execute(
        "SELECT name, generic_name, indication, contraindication, side_effects, interactions_text FROM medicines ORDER BY name"
    ).fetchall()
    rows = conn.execute("SELECT * FROM interactions ORDER BY drug_a, drug_b").fetchall()
    conn.close()
    return render_template("interactions.html", interactions=rows, medicines=medicines)


@app.route("/interactions/delete/<int:interaction_id>", methods=["POST"])
def delete_interaction(interaction_id):
    conn = get_db()
    conn.execute("DELETE FROM interactions WHERE id=?", (interaction_id,))
    conn.commit()
    conn.close()
    return redirect(url_for("interactions"))


@app.route("/billing")
def billing():
    conn = get_db()
    medicines = conn.execute(
        "SELECT id, name, generic_name, quantity, selling_price, interactions_text FROM medicines WHERE quantity > 0 ORDER BY name"
    ).fetchall()
    interactions = conn.execute("SELECT drug_a, drug_b, severity, description FROM interactions").fetchall()
    conn.close()
    return render_template("billing.html", medicines=medicines, interactions=interactions)


@app.route("/checkout", methods=["POST"])
def checkout():
    med_ids = request.form.getlist("medicine_id[]")
    quantities = request.form.getlist("sale_quantity[]")

    conn = get_db()
    items = []
    total = 0.0

    # Validate everything first, before touching stock
    for mid, qty_raw in zip(med_ids, quantities):
        if not mid or not qty_raw:
            continue
        qty = int(qty_raw)
        if qty <= 0:
            continue
        med = conn.execute("SELECT * FROM medicines WHERE id=?", (mid,)).fetchone()
        if med is None:
            conn.close()
            return "One of the selected medicines no longer exists.", 400
        if qty > med["quantity"]:
            conn.close()
            return f"Not enough stock for {med['name']} (only {med['quantity']} left).", 400
        subtotal = qty * (med["selling_price"] or 0)
        items.append({
            "medicine_id": med["id"],
            "name": med["name"],
            "quantity": qty,
            "unit_price": med["selling_price"] or 0,
            "subtotal": subtotal,
            "purchase_price": med["purchase_price"] or 0,
            "indication": med["indication"] or "",
            "contraindication": med["contraindication"] or "",
            "side_effects": med["side_effects"] or "",
        })
        total += subtotal

    if not items:
        conn.close()
        return redirect(url_for("billing"))

    cur = conn.execute(
        "INSERT INTO sales (created_at, total) VALUES (?, ?)",
        (datetime.now().isoformat(timespec="seconds"), total),
    )
    sale_id = cur.lastrowid

    for item in items:
        conn.execute(
            """INSERT INTO sale_items (sale_id, medicine_name, quantity, unit_price, subtotal,
                                        indication, contraindication, side_effects, purchase_price_at_sale)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                sale_id, item["name"], item["quantity"], item["unit_price"], item["subtotal"],
                item["indication"], item["contraindication"], item["side_effects"],
                item["purchase_price"],
            ),
        )
        conn.execute(
            "UPDATE medicines SET quantity = quantity - ? WHERE id = ?",
            (item["quantity"], item["medicine_id"]),
        )

    conn.commit()
    conn.close()
    return redirect(url_for("receipt", sale_id=sale_id))


def resolve_report_range():
    """Reads range/start_date/end_date from the query string and returns (range_key, start, end) as date objects."""
    range_key = request.args.get("range", "last7")
    today = date.today()

    if range_key == "today":
        start, end = today, today
    elif range_key == "last7":
        start, end = today - timedelta(days=6), today
    elif range_key == "last30":
        start, end = today - timedelta(days=29), today
    elif range_key == "thismonth":
        start, end = today.replace(day=1), today
    elif range_key == "custom":
        try:
            start = date.fromisoformat(request.args.get("start_date", ""))
        except ValueError:
            start = today - timedelta(days=6)
        try:
            end = date.fromisoformat(request.args.get("end_date", ""))
        except ValueError:
            end = today
    else:
        range_key = "last7"
        start, end = today - timedelta(days=6), today

    if start > end:
        start, end = end, start

    return range_key, start, end


def compute_report_data(start_s, end_s):
    """Runs the sales report queries for [start_s, end_s] (ISO date strings) and returns a dict of results."""
    # For each sale item, prefer the purchase price captured at sale time; fall back to the
    # medicine's current purchase price for older rows recorded before that column existed.
    cost_expr = "si.quantity * COALESCE(si.purchase_price_at_sale, m.purchase_price, 0)"

    conn = get_db()

    totals_row = conn.execute(
        f"""SELECT COUNT(DISTINCT s.id) as num_sales,
                   COALESCE(SUM(si.subtotal), 0) as revenue,
                   COALESCE(SUM(si.quantity), 0) as units_sold,
                   COALESCE(SUM({cost_expr}), 0) as cost
            FROM sales s
            JOIN sale_items si ON si.sale_id = s.id
            LEFT JOIN medicines m ON m.name = si.medicine_name
            WHERE date(s.created_at) BETWEEN ? AND ?""",
        (start_s, end_s),
    ).fetchone()

    revenue = totals_row["revenue"] or 0
    cost = totals_row["cost"] or 0
    profit = revenue - cost
    margin = (profit / revenue * 100) if revenue else 0

    daily_rows = conn.execute(
        f"""SELECT date(s.created_at) as day,
                   SUM(si.subtotal) as revenue,
                   SUM({cost_expr}) as cost
            FROM sales s
            JOIN sale_items si ON si.sale_id = s.id
            LEFT JOIN medicines m ON m.name = si.medicine_name
            WHERE date(s.created_at) BETWEEN ? AND ?
            GROUP BY day ORDER BY day""",
        (start_s, end_s),
    ).fetchall()

    daily = []
    for r in daily_rows:
        rev = r["revenue"] or 0
        cst = r["cost"] or 0
        daily.append({"day": r["day"], "revenue": rev, "cost": cst, "profit": rev - cst})

    max_daily_revenue = max((d["revenue"] for d in daily), default=0)
    for d in daily:
        d["bar_pct"] = round((d["revenue"] / max_daily_revenue * 100), 1) if max_daily_revenue else 0

    best_seller_rows = conn.execute(
        f"""SELECT si.medicine_name,
                   SUM(si.quantity) as qty_sold,
                   SUM(si.subtotal) as revenue,
                   SUM({cost_expr}) as cost
            FROM sales s
            JOIN sale_items si ON si.sale_id = s.id
            LEFT JOIN medicines m ON m.name = si.medicine_name
            WHERE date(s.created_at) BETWEEN ? AND ?
            GROUP BY si.medicine_name
            ORDER BY revenue DESC""",
        (start_s, end_s),
    ).fetchall()

    best_sellers = []
    for r in best_seller_rows:
        rev = r["revenue"] or 0
        cst = r["cost"] or 0
        prof = rev - cst
        best_sellers.append({
            "name": r["medicine_name"],
            "qty_sold": r["qty_sold"] or 0,
            "revenue": rev,
            "cost": cst,
            "profit": prof,
            "margin": (prof / rev * 100) if rev else 0,
        })

    conn.close()

    return {
        "revenue": revenue,
        "cost": cost,
        "profit": profit,
        "margin": margin,
        "num_sales": totals_row["num_sales"] or 0,
        "units_sold": totals_row["units_sold"] or 0,
        "daily": daily,
        "best_sellers": best_sellers,  # all medicines sold, ordered by revenue desc
    }


@app.route("/reports")
def reports():
    range_key, start, end = resolve_report_range()
    start_s, end_s = start.isoformat(), end.isoformat()
    data = compute_report_data(start_s, end_s)

    return render_template(
        "reports.html",
        range_key=range_key,
        start_date=start_s,
        end_date=end_s,
        revenue=data["revenue"],
        cost=data["cost"],
        profit=data["profit"],
        margin=data["margin"],
        num_sales=data["num_sales"],
        units_sold=data["units_sold"],
        daily=data["daily"],
        best_sellers=data["best_sellers"][:10],  # dashboard shows the top 10; export gets the full list
    )


@app.route("/export/sales_report.csv")
def export_sales_report_csv():
    range_key, start, end = resolve_report_range()
    start_s, end_s = start.isoformat(), end.isoformat()
    data = compute_report_data(start_s, end_s)

    buf = io.StringIO()
    writer = csv.writer(buf)

    writer.writerow(["Sales Report", f"{start_s} to {end_s}"])
    writer.writerow([])
    writer.writerow(["Revenue", "Cost of Goods", "Profit", "Margin %", "Invoices", "Units Sold"])
    writer.writerow([
        f"{data['revenue']:.2f}", f"{data['cost']:.2f}", f"{data['profit']:.2f}",
        f"{data['margin']:.1f}", data["num_sales"], data["units_sold"],
    ])
    writer.writerow([])

    writer.writerow(["Revenue by Day"])
    writer.writerow(["Date", "Revenue", "Cost", "Profit"])
    for d in data["daily"]:
        writer.writerow([d["day"], f"{d['revenue']:.2f}", f"{d['cost']:.2f}", f"{d['profit']:.2f}"])
    writer.writerow([])

    writer.writerow(["Medicine Sales Breakdown"])
    writer.writerow(["Medicine Name", "Units Sold", "Revenue", "Cost", "Profit", "Margin %"])
    for b in data["best_sellers"]:
        writer.writerow([
            b["name"], b["qty_sold"], f"{b['revenue']:.2f}", f"{b['cost']:.2f}",
            f"{b['profit']:.2f}", f"{b['margin']:.1f}",
        ])

    filename = f"sales_report_{start_s}_to_{end_s}.csv"
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@app.route("/export/inventory.csv")
def export_inventory_csv():
    conn = get_db()
    rows = conn.execute("SELECT * FROM medicines ORDER BY name").fetchall()
    conn.close()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Name", "Generic Name", "Batch Number", "Quantity", "Expiry Date",
        "Purchase Price", "Selling Price",
    ])
    for m in rows:
        writer.writerow([
            m["name"], m["generic_name"] or "", m["batch_number"] or "",
            m["quantity"], m["expiry_date"] or "",
            f"{(m['purchase_price'] or 0):.2f}", f"{(m['selling_price'] or 0):.2f}",
        ])

    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=inventory_{date.today().isoformat()}.csv"},
    )


@app.route("/export/reorder.csv")
def export_reorder_csv():
    try:
        threshold = int(request.args.get("threshold", 10))
    except ValueError:
        threshold = 10
    try:
        par_level = int(request.args.get("par_level", 30))
    except ValueError:
        par_level = 30
    if par_level < threshold:
        par_level = threshold

    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM medicines WHERE quantity < ? ORDER BY quantity ASC, name ASC",
        (threshold,),
    ).fetchall()
    conn.close()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Medicine Name", "Batch Number", "Current Qty", "Suggested Reorder Qty", "Purchase Price", "Est. Reorder Cost"])
    total_cost = 0.0
    for m in rows:
        suggested_qty = max(par_level - (m["quantity"] or 0), 0)
        est_cost = suggested_qty * (m["purchase_price"] or 0)
        total_cost += est_cost
        writer.writerow([
            m["name"], m["batch_number"] or "", m["quantity"], suggested_qty,
            f"{(m['purchase_price'] or 0):.2f}", f"{est_cost:.2f}",
        ])
    writer.writerow([])
    writer.writerow(["", "", "", "", "Total Estimated Cost", f"{total_cost:.2f}"])

    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=reorder_list_{date.today().isoformat()}.csv"},
    )


@app.route("/reorder")
def reorder():
    # threshold = stock level considered "low"; par_level = stock level we want to top back up to.
    try:
        threshold = int(request.args.get("threshold", 10))
    except ValueError:
        threshold = 10
    try:
        par_level = int(request.args.get("par_level", 30))
    except ValueError:
        par_level = 30
    if par_level < threshold:
        par_level = threshold

    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM medicines WHERE quantity < ? ORDER BY quantity ASC, name ASC",
        (threshold,),
    ).fetchall()
    conn.close()

    items = []
    total_cost = 0.0
    for r in rows:
        m = dict(r)
        suggested_qty = max(par_level - (m["quantity"] or 0), 0)
        est_cost = suggested_qty * (m["purchase_price"] or 0)
        total_cost += est_cost
        m["suggested_qty"] = suggested_qty
        m["est_cost"] = est_cost
        items.append(m)

    return render_template(
        "reorder.html",
        items=items,
        threshold=threshold,
        par_level=par_level,
        total_cost=total_cost,
    )


@app.route("/receipt/<int:sale_id>")
def receipt(sale_id):
    conn = get_db()
    sale = conn.execute("SELECT * FROM sales WHERE id=?", (sale_id,)).fetchone()
    items = conn.execute("SELECT * FROM sale_items WHERE sale_id=?", (sale_id,)).fetchall()
    conn.close()
    if sale is None:
        return redirect(url_for("billing"))
    return render_template("receipt.html", sale=sale, items=items)


init_db()  # ensures the table exists whether run directly or via gunicorn

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=True)
