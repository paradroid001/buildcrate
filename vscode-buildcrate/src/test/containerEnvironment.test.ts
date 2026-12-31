import assert from "node:assert/strict";
import test from "node:test";
import { parseContainerEnvironment } from "../containerEnvironment";

test("reads attach environment values without interpreting shell syntax", () => {
  assert.deepEqual(parseContainerEnvironment('{"DISPLAY":":0","VALUE":"a=b $HOME"}'), {
    DISPLAY: ":0",
    VALUE: "a=b $HOME",
  });
  assert.deepEqual(parseContainerEnvironment("{}"), {});
  assert.equal(Object.hasOwn(parseContainerEnvironment('{"__proto__":"value"}'), "__proto__"), true);
});

test("rejects malformed or invalid attach environment values", () => {
  for (const value of ["[]", "null", '{"BAD-NAME":"x"}', '{"DISPLAY":5}', '{"A":"\\u0000"}', "{"]) {
    assert.throws(() => parseContainerEnvironment(value));
  }
});
