import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { NuqsTestingAdapter } from "nuqs/adapters/testing";
import { MemoryRouter } from "react-router";
import { describe, expect, it, vi } from "vitest";
import { loadDoctrineMatrix } from "../../api/corporation";
import CorporationDoctrineMatrix from "./DoctrineMatrix";

vi.mock("../../api/corporation", () => ({
  loadDoctrineMatrix: vi.fn(),
}));
vi.mock("../../Components/Corporation/CorporationSelect", () => ({
  default: () => <div data-testid="corp-select" />,
}));

const character = (id: number, name: string) => ({
  character_id: id,
  character_name: name,
  corporation_id: 123,
  corporation_name: "Test Corp",
});

const matrix = {
  corporation: { corporation_id: 123, corporation_name: "Test Corp" },
  doctrines: ["Ferox", "Muninn"],
  members: [
    {
      character: character(1, "Main One"),
      characters: [character(1, "Main One"), character(2, "Alt Two")],
      doctrines: {
        Ferox: {
          character_id: 2,
          skill_reqs: { _meta: { total_sp: 100, trained_sp: 100 } },
          skills: {},
          queue: {},
        },
        Muninn: {
          character_id: 1,
          skill_reqs: { _meta: { total_sp: 100, trained_sp: 40 }, Gunnery: 5 },
          skills: { Gunnery: { active_level: 3, trained_level: 3 } },
          queue: { Gunnery: 4 },
        },
      },
    },
  ],
};

const renderPage = (searchParams = "") => {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <MemoryRouter>
      <QueryClientProvider client={queryClient}>
        <NuqsTestingAdapter searchParams={searchParams}>
          <CorporationDoctrineMatrix />
        </NuqsTestingAdapter>
      </QueryClientProvider>
    </MemoryRouter>,
  );
};

describe("CorporationDoctrineMatrix", () => {
  it("does not load anything until a corporation is selected", () => {
    renderPage();
    expect(loadDoctrineMatrix).not.toHaveBeenCalled();
  });

  it("shows one column per doctrine and the best character's result per cell", async () => {
    vi.mocked(loadDoctrineMatrix).mockResolvedValue(matrix);
    renderPage("?cid=123");

    expect(await screen.findByText("Main One")).toBeInTheDocument();
    expect(loadDoctrineMatrix).toHaveBeenCalledWith(123);
    expect(screen.getByText("Ferox")).toBeInTheDocument();
    expect(screen.getByText("Muninn")).toBeInTheDocument();
    expect(screen.getByLabelText("Ferox: Alt Two")).toHaveClass("btn-success");
    const failed = screen.getByLabelText("Muninn: Main One");
    expect(failed).toHaveClass("btn-danger");
    expect(failed).toHaveTextContent("40%");
  });

  it("says so when no doctrine is shown on audit", async () => {
    vi.mocked(loadDoctrineMatrix).mockResolvedValue({ ...matrix, doctrines: [] });
    renderPage("?cid=123");
    expect(await screen.findByText("No doctrines are shown on audit.")).toBeInTheDocument();
  });
});
