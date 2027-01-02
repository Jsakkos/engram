import "@testing-library/jest-dom";
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import HistoryPage from "./HistoryPage";
import * as client from "../api/client";

vi.mock("../api/client", async (orig) => ({
  ...(await orig<typeof import("../api/client")>()),
  apiFetch: vi.fn(),
}));

const EMPTY_STATS = {
  total_jobs: 0,
  completed_jobs: 0,
  failed_jobs: 0,
  tv_count: 0,
  movie_count: 0,
  total_titles_ripped: 0,
  avg_processing_seconds: null,
  common_errors: [],
  recent_jobs: [],
  daily_throughput: [],
};

const DETAIL = {
  id: 7,
  volume_label: "SOME_DISC",
  drive_id: "E:",
  content_type: "movie",
  state: "completed",
  disc_number: 1,
  staging_path: "/staging/job_7",
  titles: [],
};

function renderDetail(note: string | null) {
  vi.mocked(client.apiFetch).mockImplementation(async (url: URL | RequestInfo) => {
    const path = String(url);
    if (path.includes("/detail")) return { ...DETAIL, makemkv_profile_note: note };
    return path.startsWith("/api/jobs/stats") ? EMPTY_STATS : [];
  });
  render(
    <MemoryRouter initialEntries={["/history/7"]}>
      <Routes>
        <Route path="/history/:jobId" element={<HistoryPage />} />
      </Routes>
    </MemoryRouter>
  );
}

describe("HistoryPage custom MakeMKV profile (#993)", () => {
  it("says why the profile was not applied", async () => {
    renderDetail("Profile file not found: /p/gone.mmcp.xml");
    expect(
      await screen.findByText("Not applied. Profile file not found: /p/gone.mmcp.xml")
    ).toBeInTheDocument();
  });

  it("shows nothing when there is no note", async () => {
    renderDetail(null);
    await screen.findByText("/staging/job_7");
    expect(screen.queryByText(/Not applied/)).not.toBeInTheDocument();
  });
});
