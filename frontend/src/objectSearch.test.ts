import { describe, expect, it } from "vitest";
import { filterColumns, filterObjects, objectValue, splitNames, type PickerObject } from "./objectSearch";

const T = (name: string, schema: string | null = null): PickerObject => ({ name, schema, kind: "table" });
const V = (name: string, schema: string | null = null): PickerObject => ({ name, schema, kind: "view" });
const items = [T("customers", "SALES"), T("customer_addresses", "SALES"), T("orders", "SALES"), T("ar_customer_balances", "FIN"), T("CUSTOMERS", "HR"),
  V("v_active_customers", "SALES"), V("eu_departments"), T("departments")];
const names = (xs: PickerObject[]) => xs.map(objectValue);

describe("object picker search", () => {
  it("stores SCHEMA.NAME, or the bare name when the database has no schemas", () => {
    expect(objectValue(T("orders", "SALES"))).toBe("SALES.orders");
    expect(objectValue(T("orders"))).toBe("orders");
  });

  it("lists everything sorted when nothing is typed, and filters by kind", () => {
    expect(filterObjects(items, "")).toHaveLength(items.length);
    expect(names(filterObjects(items, "", "view"))).toEqual(["eu_departments", "SALES.v_active_customers"]);
    expect(filterObjects(items, "   ", "table").every((o) => o.kind === "table")).toBe(true);
  });

  it("is case-insensitive and ranks exact, then prefix, then word-start, then anywhere", () => {
    const exact = names(filterObjects(items, "CUSTOMERS", "table"));
    expect(exact.slice(0, 2).sort()).toEqual(["HR.CUSTOMERS", "SALES.customers"]);  // exact name, whatever the case
    expect(exact).toHaveLength(2);                                                    // "ar_customer_balances" has no "customers"
    const r = names(filterObjects(items, "customer", "table"));
    expect(r.slice(0, 3).sort()).toEqual(["HR.CUSTOMERS", "SALES.customer_addresses", "SALES.customers"]);  // name starts with it
    expect(r[3]).toBe("FIN.ar_customer_balances");                                                         // a word of the name starts with it
    expect(names(filterObjects(items, "tomer", "table"))).toHaveLength(4);                                   // anywhere
  });

  it("matches the schema too, and every word must match", () => {
    expect(names(filterObjects(items, "sales cust"))).toEqual(expect.arrayContaining(["SALES.customers", "SALES.customer_addresses", "SALES.v_active_customers"]));
    expect(names(filterObjects(items, "sales cust"))).not.toContain("HR.CUSTOMERS");
    expect(names(filterObjects(items, "fin."))).toEqual(["FIN.ar_customer_balances"]);
    expect(filterObjects(items, "nothing_like_this")).toEqual([]);
  });

  it("finds a view only when views are asked for", () => {
    expect(names(filterObjects(items, "active", "table"))).toEqual([]);
    expect(names(filterObjects(items, "active", "view"))).toEqual(["SALES.v_active_customers"]);
    expect(names(filterObjects(items, "active"))).toEqual(["SALES.v_active_customers"]);
  });
});

describe("column picker search", () => {
  const cols = [{ name: "order_id", type: "INTEGER" }, { name: "customer_code", type: "VARCHAR(10)" }, { name: "order_date", type: "DATE" }, { name: "amount" }, { name: "CustomerName" }];

  it("keeps the table's column order when nothing is typed, and leaves out columns already chosen (any case)", () => {
    expect(filterColumns(cols, "").map((c) => c.name)).toEqual(["order_id", "customer_code", "order_date", "amount", "CustomerName"]);
    expect(filterColumns(cols, "", ["ORDER_ID", "amount"]).map((c) => c.name)).toEqual(["customer_code", "order_date", "CustomerName"]);
  });

  it("ranks prefix matches before word matches before anywhere", () => {
    expect(filterColumns(cols, "order").map((c) => c.name)).toEqual(["order_date", "order_id"]);
    expect(filterColumns(cols, "date").map((c) => c.name)).toEqual(["order_date"]);
    expect(filterColumns(cols, "cust").map((c) => c.name)).toEqual(["customer_code", "CustomerName"]);
    expect(filterColumns(cols, "code", ["customer_code"])).toEqual([]);
  });

  it("splits typed or pasted text into column names", () => {
    expect(splitNames(" a, b ;c\nd,, ")).toEqual(["a", "b", "c", "d"]);
    expect(splitNames("A, a, b", ["B"])).toEqual(["A"]);  // repeats (any case) and names already chosen are dropped
    expect(splitNames("   ")).toEqual([]);
  });
});
