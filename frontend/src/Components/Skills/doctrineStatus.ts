import { DoctrineSkillList, DoctrineSkillReqs } from "./DoctrineTypes";

// The three states a doctrine check can be in - the same rules DoctrineCheck
// colours its buttons by: nothing missing, everything missing is trained but
// not usable on an alpha clone, or skills still to train.
export type DoctrineStatus = "passed" | "alpha" | "failed";

export interface DoctrineResult {
  status: DoctrineStatus;
  // % of the doctrine's SP trained
  percent: number;
  // skill name -> level still needed
  missing: Record<string, number>;
}

export const doctrineResult = (
  skill_reqs: DoctrineSkillReqs,
  skill_list: DoctrineSkillList,
): DoctrineResult => {
  const { _meta, ...rest } = skill_reqs;
  const missing = rest as Record<string, number>;
  const names = Object.keys(missing);
  const percent = _meta?.total_sp ? Math.floor((_meta.trained_sp / _meta.total_sp) * 100) : 100;
  if (names.length === 0) {
    return { status: "passed", percent, missing };
  }
  const alpha = names.every((k) => (skill_list[k]?.trained_level ?? 0) >= Number(missing[k]));
  return { status: alpha ? "alpha" : "failed", percent, missing };
};

export const statusVariant: Record<DoctrineStatus, string> = {
  passed: "success",
  alpha: "warning",
  failed: "danger",
};
