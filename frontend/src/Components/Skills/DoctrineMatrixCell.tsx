import { useState } from "react";
import { Button, OverlayTrigger, Tooltip } from "react-bootstrap";
import { DoctrineModal } from "./DoctrineModal";
import { DoctrineQueue, DoctrineSkillList, DoctrineSkillReqs } from "./DoctrineTypes";
import { doctrineResult, statusVariant } from "./doctrineStatus";

// One cell of the corporation doctrine matrix: the member's best character
// for the doctrine, coloured like DoctrineCheck. A click on a cell that is
// not passed opens the missing skills.
export const DoctrineMatrixCell = ({
  doctrine,
  characterName,
  skill_reqs,
  skill_list,
  queue = {},
}: {
  doctrine: string;
  characterName: string;
  skill_reqs: DoctrineSkillReqs;
  skill_list: DoctrineSkillList;
  queue?: DoctrineQueue;
}) => {
  const [show, setShow] = useState(false);
  const { status, percent, missing } = doctrineResult(skill_reqs, skill_list);

  const label =
    status === "passed" ? (
      <i className="fa-solid fa-check"></i>
    ) : status === "alpha" ? (
      <i className="fa-solid fa-circle-exclamation"></i>
    ) : (
      `${percent}%`
    );

  return (
    <>
      <OverlayTrigger
        placement="top"
        overlay={<Tooltip id={`matrix-${doctrine}-${characterName}`}>{characterName}</Tooltip>}
      >
        <Button
          size="sm"
          variant={statusVariant[status]}
          className="w-100 text-nowrap"
          aria-label={`${doctrine}: ${characterName}`}
          onClick={() => status !== "passed" && setShow(true)}
        >
          {label}
        </Button>
      </OverlayTrigger>
      {status !== "passed" && (
        <DoctrineModal
          name={`${doctrine} (${characterName})`}
          skill_reqs={missing}
          {...{ show, setShow, skill_list, queue }}
        />
      )}
    </>
  );
};
