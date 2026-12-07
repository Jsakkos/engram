import "@testing-library/jest-dom";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { TrackGrid } from "./TrackGrid";
import type { Track } from "./DiscCard";

function makeTrack(overrides: Partial<Track> = {}): Track {
  return {
    id: "1",
    title: "Hammers and Veils",
    duration: "43:51",
    state: "matched",
    progress: 100,
    ...overrides,
  };
}

describe("TrackGrid — provenance rendering", () => {
  it("full-file engram match: shows confidence, FULL-FILE tag, Engram icon chip, no votes", () => {
    render(
      <TrackGrid
        tracks={[
          makeTrack({
            finalMatch: "S02E18",
            finalMatchConfidence: 0.93,
            matchSource: "engram",
            matchMethod: "full_file",
          }),
        ]}
      />,
    );
    // The episode span renders "→ S02E18" as one node, so match a substring.
    expect(screen.getByText(/S02E18/)).toBeInTheDocument();
    expect(screen.getByText("93%")).toBeInTheDocument();
    expect(screen.getByText("FULL-FILE")).toBeInTheDocument();
    expect(screen.getByTestId("source-badge-engram")).toBeInTheDocument();
  });

  it("chunk-vote engram match: shows votes and no FULL-FILE tag", () => {
    render(
      <TrackGrid
        tracks={[
          makeTrack({
            title: "The Bracebridge Dinner",
            finalMatch: "S02E17",
            finalMatchConfidence: 0.71,
            finalMatchVotes: 3,
            finalMatchTargetVotes: 10,
            matchSource: "engram",
            matchMethod: "chunk_vote",
          }),
        ]}
      />,
    );
    expect(screen.getByText("71%")).toBeInTheDocument();
    expect(screen.getByText("3/10")).toBeInTheDocument();
    expect(screen.queryByText("FULL-FILE")).not.toBeInTheDocument();
  });

  it("discdb match: text chip, confidence, no method tag", () => {
    render(
      <TrackGrid
        tracks={[
          makeTrack({
            title: "Nick and Nora",
            finalMatch: "S02E05",
            finalMatchConfidence: 0.99,
            matchSource: "discdb",
          }),
        ]}
      />,
    );
    expect(screen.getByTestId("source-badge-discdb")).toBeInTheDocument();
    expect(screen.getByText("99%")).toBeInTheDocument();
    expect(screen.queryByText("FULL-FILE")).not.toBeInTheDocument();
  });

  it("matched track with missing match_source still gets an Engram chip", () => {
    render(
      <TrackGrid
        tracks={[makeTrack({ finalMatch: "S02E19", finalMatchConfidence: 0.9 })]}
      />,
    );
    expect(screen.getByTestId("source-badge-engram")).toBeInTheDocument();
  });

  it("review track with a stale match_source shows no provider chip or method tag", () => {
    render(
      <TrackGrid
        tracks={[
          makeTrack({
            title: "Run Away, Little Boy",
            state: "review",
            finalMatch: "S02E09",
            finalMatchConfidence: 0.42,
            matchSource: "engram",
            matchMethod: "full_file",
            videoResolution: "1080p",
          }),
        ]}
      />,
    );
    expect(screen.queryByTestId("source-badge-engram")).not.toBeInTheDocument();
    // The resolution chip forces the badge row to render, but no FULL-FILE tag
    // should leak onto a non-matched track.
    expect(screen.queryByText("FULL-FILE")).not.toBeInTheDocument();
  });

  it("chromaprint match: renders the engram_chromaprint icon chip with the fingerprint node", () => {
    render(
      <TrackGrid
        tracks={[
          makeTrack({
            title: "Presenting Lorelai Gilmore",
            finalMatch: "S02E06",
            finalMatchConfidence: 0.95,
            matchSource: "engram_chromaprint",
            matchMethod: "chunk_vote",
          }),
        ]}
      />,
    );
    const chip = screen.getByTestId("source-badge-engram_chromaprint");
    expect(chip).toBeInTheDocument();
    // The fingerprint variant draws a filled center node (a magenta <circle>).
    const node = chip.querySelector("circle");
    expect(node).not.toBeNull();
    expect(node!.getAttribute("fill")).toBe("#ff3d7f");
  });
});

describe("TrackGrid — skip affordance", () => {
  it("offers SKIP for a pending track", () => {
    render(
      <TrackGrid
        tracks={[makeTrack({ id: "7", state: "pending" })]}
        onSkipTrack={() => {}}
      />,
    );
    expect(screen.getByTestId("skip-track-7")).toBeInTheDocument();
  });

  it("does NOT offer SKIP for a queued track — it is already ripped to disk", () => {
    render(
      <TrackGrid
        tracks={[makeTrack({ id: "8", state: "queued" })]}
        onSkipTrack={() => {}}
      />,
    );
    expect(screen.queryByTestId("skip-track-8")).not.toBeInTheDocument();
  });

  it("still offers UN-SKIP for a skipped track", () => {
    render(
      <TrackGrid
        tracks={[makeTrack({ id: "9", state: "skipped" })]}
        onUnskipTrack={() => {}}
      />,
    );
    expect(screen.getByTestId("unskip-track-9")).toBeInTheDocument();
  });
});

describe("TrackGrid: auto-skipped short tracks", () => {
  const reason = "Short track (6m): under the 38m TMDB episode runtime";

  it("shows the reason per track and a card-level count", () => {
    render(
      <TrackGrid
        onUnskipTrack={() => {}}
        tracks={[
          makeTrack({ id: "1", state: "pending" }),
          makeTrack({ id: "2", state: "skipped", autoSkipReason: reason }),
          makeTrack({ id: "3", state: "skipped", autoSkipReason: reason }),
        ]}
      />,
    );
    expect(screen.getByTestId("auto-skip-note")).toHaveTextContent(
      "Auto-skipped 2 short tracks (extras policy: skip). Un-skip any you want ripped.",
    );
    expect(screen.getByTestId("auto-skip-reason-2")).toHaveTextContent(reason);
    expect(screen.getAllByText("AUTO-SKIPPED, WILL NOT RIP")).toHaveLength(2);
    expect(screen.getByTestId("unskip-track-2")).toBeInTheDocument();
  });

  it("manual skips get no note and keep the plain label", () => {
    render(<TrackGrid tracks={[makeTrack({ id: "1", state: "skipped" })]} />);
    expect(screen.queryByTestId("auto-skip-note")).not.toBeInTheDocument();
    expect(screen.getByText("SKIPPED, WILL NOT RIP")).toBeInTheDocument();
  });
});

describe("TrackGrid: auto-skipped duplicate tracks", () => {
  const duplicate = (id: string, of: number, source: string) =>
    makeTrack({
      id,
      state: "skipped",
      autoSkipReason: `Same video as title ${of} (${source})`,
      duplicateOf: of,
    });

  it("counts duplicates apart from short tracks", () => {
    render(
      <TrackGrid
        onUnskipTrack={() => {}}
        tracks={[
          makeTrack({ id: "1", state: "pending" }),
          makeTrack({ id: "3", state: "skipped", autoSkipReason: "Short track (4m)" }),
          duplicate("5", 1, "00802.mpls"),
          duplicate("6", 4, "00800.mpls"),
        ]}
      />,
    );
    expect(screen.getByTestId("auto-skip-note")).toHaveTextContent(
      "Auto-skipped 1 short track (extras policy: skip) and 2 duplicate tracks " +
        "(same video as another track). Un-skip any you want ripped.",
    );
    expect(screen.getByTestId("auto-skip-reason-5")).toHaveTextContent(
      "Same video as title 1 (00802.mpls)",
    );
    expect(screen.getByTestId("unskip-track-5")).toBeInTheDocument();
  });

  it("does not blame the extras policy when only duplicates were skipped", () => {
    render(<TrackGrid tracks={[duplicate("5", 1, "00802.mpls")]} />);
    expect(screen.getByTestId("auto-skip-note")).toHaveTextContent(
      "Auto-skipped 1 duplicate track (same video as another track).",
    );
    expect(screen.getByTestId("auto-skip-note")).not.toHaveTextContent("extras policy");
  });
});

describe("TrackGrid: facts on an unripped track", () => {
  const playlist = {
    fileSizeBytes: 32_265_867_264,
    chapterCount: 9,
    sourceFilename: "00802.mpls",
  };

  it("shows size, chapters and source while the track is still to be ripped", () => {
    render(
      <TrackGrid
        tracks={[
          makeTrack({ id: "1", state: "pending", ...playlist }),
          // The bare clip of the same episode: no chapters to show
          makeTrack({
            id: "5",
            state: "skipped",
            fileSizeBytes: 32_265_867_264,
            sourceFilename: "00047.m2ts",
          }),
        ]}
      />,
    );
    expect(screen.getByTestId("track-facts-1")).toHaveTextContent(
      "30.0 GB · 9 chapters · 00802.mpls",
    );
    expect(screen.getByTestId("track-facts-5")).toHaveTextContent("30.0 GB · 00047.m2ts");
  });

  it("leaves a ripped track to its filename and match", () => {
    render(<TrackGrid tracks={[makeTrack({ id: "1", state: "matched", ...playlist })]} />);
    expect(screen.queryByTestId("track-facts-1")).not.toBeInTheDocument();
  });

  it("renders no empty line when the scan gave nothing", () => {
    render(<TrackGrid tracks={[makeTrack({ id: "1", state: "pending" })]} />);
    expect(screen.queryByTestId("track-facts-1")).not.toBeInTheDocument();
  });
});
