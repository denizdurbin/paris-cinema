import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { SourceBanner } from "./SourceBanner";

afterEach(cleanup);

describe("SourceBanner", () => {
  it("does not promise older data that may not exist when a source is down", () => {
    render(
      <SourceBanner
        sources={[
          { slug: "dulac", ok: false, ok_venues: 0, failed_venues: { arlequin: "502" } },
        ]}
      />
    );
    expect(
      screen.getByText(/dulac unavailable — some listings may be older or missing/)
    ).toBeTruthy();
  });
});
