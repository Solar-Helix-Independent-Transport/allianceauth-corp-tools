import { describe, expect, it } from "vitest";
import { doctrineResult } from "./doctrineStatus";

const meta = (trained_sp: number) => ({ _meta: { total_sp: 200, trained_sp } });

describe("doctrineResult", () => {
  it("passes when nothing is missing", () => {
    expect(doctrineResult(meta(200), {})).toEqual({
      status: "passed",
      percent: 100,
      missing: {},
    });
  });

  it("is alpha restricted when every missing skill is trained high enough", () => {
    const result = doctrineResult(
      { ...meta(200), Gunnery: 5 },
      { Gunnery: { active_level: 4, trained_level: 5 } },
    );
    expect(result.status).toBe("alpha");
    expect(result.missing).toEqual({ Gunnery: 5 });
  });

  it("fails when a skill still has to be trained, with the trained percentage", () => {
    const result = doctrineResult(
      { ...meta(50), Gunnery: 5 },
      { Gunnery: { active_level: 3, trained_level: 3 } },
    );
    expect(result.status).toBe("failed");
    expect(result.percent).toBe(25);
  });

  it("treats a skill the character does not have as untrained", () => {
    expect(doctrineResult({ ...meta(0), Gunnery: 1 }, {}).status).toBe("failed");
  });
});
