import { describe, expect, it } from "vitest";
import { diff } from "./versionDiff";

describe("material version comparison", () => {
  it.each([
    ["a\nb\nc", "a\nc"], ["", "\n"], ["\n\na\nb\na", "a\na\nb\nb"],
    ["title: A # before\n", "title: B # after\n"], ["same", "same"],
  ])("keeps both sources exactly, including whitespace and duplicate lines", (before, after) => {
    const { lines } = diff(before, after);
    expect(lines.filter((l) => l.kind !== "added").map((l) => l.text).join("\n")).toBe(before);
    expect(lines.filter((l) => l.kind !== "removed").map((l) => l.text).join("\n")).toBe(after);
  });

  it("shows changed row numbers and bounds the LCS workspace", () => {
    const result = diff("a\nb\nc\nd", "a\nB\nc\nD");
    expect(result).toMatchObject({ added: 2, removed: 2, compact: false });
    expect(result.lines[1]).toEqual({ before: 2, kind: "removed", text: "b" });
    expect(result.lines[2]).toEqual({ after: 2, kind: "added", text: "B" });
    expect(diff("a\n".repeat(5000), "b\n".repeat(5000))).toMatchObject({
      compact: true, removed: 5000, added: 5000,
    });
  });
});
