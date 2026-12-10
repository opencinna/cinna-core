import assert from "node:assert/strict"
import test from "node:test"
import { filterBundles } from "../src/components/Admin/ServerChannels/autoInstallPickerFilter.ts"

const bundles = [
  {
    display_name: "Invoice Helper",
    id: "acme-invoices",
    publisher: { display_name: "Acme Corp" },
  },
  {
    display_name: "Travel Planner",
    id: "trip-bot",
    publisher: { display_name: "Globex" },
  },
  { display_name: "Notes", id: "notes", publisher: null },
  { display_name: "Orphan", id: "orphan" },
]

const names = (q) => filterBundles(bundles, q).map((b) => b.display_name)

test("blank or whitespace query keeps everything in order", () => {
  assert.deepEqual(
    names(""),
    bundles.map((b) => b.display_name),
  )
  assert.deepEqual(
    names("   "),
    bundles.map((b) => b.display_name),
  )
})

test("matches display name case-insensitively", () => {
  assert.deepEqual(names("TRAVEL"), ["Travel Planner"])
})

test("matches the bundle id", () => {
  assert.deepEqual(names("trip-BOT"), ["Travel Planner"])
})

test("matches the publisher display name", () => {
  assert.deepEqual(names("globex"), ["Travel Planner"])
})

test("a term in several fields returns the bundle once", () => {
  assert.deepEqual(names("acme"), ["Invoice Helper"])
})

test("tolerates a missing or null publisher", () => {
  assert.deepEqual(names("orphan"), ["Orphan"])
  assert.deepEqual(names("nobody"), [])
})

test("does not mutate or alias the input", () => {
  const out = filterBundles(bundles, "")
  assert.notEqual(out, bundles)
})
