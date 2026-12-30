import { useMemo } from "react";
import { useTranslation } from "react-i18next";
import { useQuery } from "@tanstack/react-query";
import { ColumnDef, createColumnHelper, Row } from "@tanstack/react-table";
import TableWrapper from "../../Components/Tables/BaseTable/TableWrapper";
import CorporationFilterBar from "../../Components/Corporation/CorporationFilterBar";
import { useCorporationId } from "../../Components/Corporation/useCorporationId";
import { CorpLoader, ErrorLoader } from "../../Components/Loaders/loaders";
import { CharacterPortrait } from "../../Components/EveImages/EveImages";
import { DoctrineMatrixCell } from "../../Components/Skills/DoctrineMatrixCell";
import {
  DoctrineQueue,
  DoctrineSkillList,
  DoctrineSkillReqs,
} from "../../Components/Skills/DoctrineTypes";
import { doctrineResult, DoctrineStatus } from "../../Components/Skills/doctrineStatus";
import { loadDoctrineMatrix } from "../../api/corporation";
import { components } from "../../api/CtApi";
import styles from "./DoctrineMatrix.module.css";

type Member = components["schemas"]["DoctrineMatrixMember"];
type Cell = components["schemas"]["DoctrineMatrixCell"];

// Order of a cell when its column is sorted: passed, alpha restricted,
// failed by trained SP, then members without any skills for it.
const statusOrder: Record<DoctrineStatus, number> = { passed: 2, alpha: 1, failed: 0 };

// BaseTable falls back to a fresh `[]` on every render while there's no
// data, which TanStack Table sees as new data each time and re-renders
// forever. A shared empty list keeps the reference stable while loading.
const NO_MEMBERS: Member[] = [];

const cellResult = (cell?: Cell) =>
  cell
    ? doctrineResult(cell.skill_reqs as DoctrineSkillReqs, cell.skills as DoctrineSkillList)
    : undefined;

const cellSortValue = (row: Row<Member>, columnId: string) => {
  const result = cellResult(row.original.doctrines[columnId.slice("doctrine:".length)]);
  return result ? statusOrder[result.status] * 1000 + result.percent : -1;
};

const CorporationDoctrineMatrix = () => {
  const { t } = useTranslation();
  const corporationID = useCorporationId();

  const { data, isFetching, error } = useQuery({
    queryKey: ["corp-doctrines", corporationID],
    queryFn: () => loadDoctrineMatrix(corporationID),
    enabled: corporationID > 0,
    refetchOnWindowFocus: false,
  });

  const columns = useMemo(() => {
    const columnHelper = createColumnHelper<Member>();
    const statusLabel: Record<string, string> = {
      passed: t("Passed"),
      alpha: t("Alpha Restricted"),
      failed: t("Failed"),
      none: t("No Skills"),
    };
    const memberColumn = columnHelper.accessor((m) => m.character.character_name, {
      id: "member",
      header: t("Member"),
      cell: (cell) => {
        const member = cell.row.original;
        return (
          <div className="d-flex align-items-center text-nowrap">
            <CharacterPortrait
              character_id={member.character.character_id}
              size={32}
              height={32}
              width={32}
              className="rounded-circle me-2"
            />
            <div>
              <div>{member.character.character_name}</div>
              {member.characters.length > 1 && (
                <div className="small text-secondary">
                  {t("{{count}} characters", { count: member.characters.length })}
                </div>
              )}
            </div>
          </div>
        );
      },
    });
    const doctrineColumns = (data?.doctrines ?? []).map((name) =>
      columnHelper.accessor((m) => cellResult(m.doctrines[name])?.status ?? "none", {
        id: `doctrine:${name}`,
        header: name,
        sortingFn: (a, b, id) => cellSortValue(a, id) - cellSortValue(b, id),
        meta: { filterOptionLabel: (value: string) => statusLabel[value] ?? value },
        cell: (cell) => {
          const member = cell.row.original;
          const result = member.doctrines[name];
          if (!result) {
            return <span className="text-secondary">-</span>;
          }
          const character = member.characters.find((c) => c.character_id === result.character_id);
          return (
            <DoctrineMatrixCell
              doctrine={name}
              characterName={character?.character_name ?? member.character.character_name}
              skill_reqs={result.skill_reqs as DoctrineSkillReqs}
              skill_list={result.skills as DoctrineSkillList}
              queue={result.queue as DoctrineQueue}
            />
          );
        },
      }),
    );
    return [memberColumn, ...doctrineColumns] as ColumnDef<Member, unknown>[];
  }, [data?.doctrines, t]);

  const body = !corporationID ? (
    <CorpLoader />
  ) : error ? (
    <ErrorLoader title={t("Error")} message={t("Unable to load the doctrine matrix.")} />
  ) : data && data.doctrines.length === 0 ? (
    <p className="text-center text-secondary my-4">{t("No doctrines are shown on audit.")}</p>
  ) : (
    <div className={styles.matrix}>
      <TableWrapper
        data={data?.members ?? NO_MEMBERS}
        {...{ isFetching, columns }}
        initialState={{ pagination: { pageIndex: 0, pageSize: 60 } }}
      />
    </div>
  );

  return (
    <>
      <CorporationFilterBar />
      {body}
    </>
  );
};

export default CorporationDoctrineMatrix;
