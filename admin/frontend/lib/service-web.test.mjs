import test from "node:test";
import assert from "node:assert/strict";
import { serviceWebURL } from "./service-web.ts";

test("HTTPS entries retain management paths without duplication", () => {
  assert.equal(serviceWebURL({ Name: "cpa", webUrl: ":18317/management.html", webScheme: "https" }, "192.168.2.1"), "https://192.168.2.1:18317/management.html");
  assert.equal(serviceWebURL({ Name: "rclone", webUrl: ":15573/#/dashboard", webScheme: "https" }, "router.test"), "https://router.test:15573/#/dashboard");
});
test("IPv6 HTTPS hosts remain valid", () => {
  for (const host of ["fd00::1", "[fd00::1]"]) {
    assert.equal(serviceWebURL({ Name: "keeper", webUrl: ":18320", webScheme: "https" }, host), "https://[fd00::1]:18320/");
  }
});
test("legacy HTTP entries keep working", () => {
  assert.equal(serviceWebURL({ Name: "cpa", webUrl: ":8317" }, "192.168.2.1"), "http://192.168.2.1:8317/management.html");
});
test("secure entries take priority while legacy metadata remains intact", () => {
  assert.equal(serviceWebURL({ Name: "cpa", webUrl: ":8317", secureWebUrl: ":18317/management.html" }, "192.168.2.1"), "https://192.168.2.1:18317/management.html");
});
