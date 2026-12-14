import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { restoreMatchMedia, stubViewport } from "../../test-utils/viewport";
import { ReviewSplit } from "./ReviewSplit";

const list = <div data-testid="fake-list">LIST</div>;
const inspector = <div data-testid="fake-inspector">INSPECTOR</div>;
const pane = (id: string) => screen.getByTestId(`review-pane-${id}`);

afterEach(() => restoreMatchMedia());

describe("ReviewSplit", () => {
  it("keeps the side-by-side split on desktop with no tabs", () => {
    stubViewport(1280);
    render(<ReviewSplit list={list} inspector={inspector} />);
    expect(screen.getByTestId("review-split").dataset.layout).toBe("split");
    expect(screen.queryByRole("tablist")).toBeNull();
    expect(screen.getByTestId("fake-list")).toBeTruthy();
    expect(screen.getByTestId("fake-inspector")).toBeTruthy();
  });

  it("stacks on phone, titles first, inspector still mounted", () => {
    stubViewport(375);
    render(<ReviewSplit list={list} inspector={inspector} />);
    expect(screen.getByTestId("review-split").dataset.layout).toBe("stacked");
    const tabs = screen.getAllByRole("tab");
    expect(tabs.map((t) => t.textContent)).toEqual(["Titles", "Inspector"]);
    expect(tabs[0].getAttribute("aria-selected")).toBe("true");
    expect(pane("titles").hidden).toBe(false);
    expect(pane("inspector").hidden).toBe(true);
    expect(screen.getByTestId("fake-inspector")).toBeTruthy();
  });

  it("switches panes on tab click", () => {
    stubViewport(375);
    render(<ReviewSplit list={list} inspector={inspector} />);
    fireEvent.click(screen.getByTestId("review-tab-inspector"));
    expect(pane("inspector").hidden).toBe(false);
    expect(pane("titles").hidden).toBe(true);
  });

  it("switches panes with arrow keys", () => {
    stubViewport(375);
    render(<ReviewSplit list={list} inspector={inspector} />);
    fireEvent.keyDown(screen.getByRole("tablist"), { key: "ArrowRight" });
    expect(screen.getByTestId("review-tab-inspector").getAttribute("aria-selected")).toBe("true");
    fireEvent.keyDown(screen.getByRole("tablist"), { key: "ArrowLeft" });
    expect(screen.getByTestId("review-tab-titles").getAttribute("aria-selected")).toBe("true");
  });

  it("jumps to the inspector when the selected title changes on phone", () => {
    stubViewport(375);
    const { rerender } = render(<ReviewSplit list={list} inspector={inspector} selectionKey={1} />);
    expect(pane("titles").hidden).toBe(false);
    rerender(<ReviewSplit list={list} inspector={inspector} selectionKey={2} />);
    expect(pane("inspector").hidden).toBe(false);
  });

  // ReviewQueue auto-selects the first title after load (null -> id); that is
  // not the user picking one, so the phone must stay on Titles.
  it("stays on titles when the first title is auto-selected on load", () => {
    stubViewport(375);
    const { rerender } = render(
      <ReviewSplit list={list} inspector={inspector} selectionKey={null} />,
    );
    rerender(<ReviewSplit list={list} inspector={inspector} selectionKey={1} />);
    expect(pane("titles").hidden).toBe(false);
    expect(pane("inspector").hidden).toBe(true);
  });
});
