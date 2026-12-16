import { render, screen } from "@testing-library/react";
import { App } from "./App.tsx";

test("renders the app heading", () => {
  render(<App />);
  expect(screen.getByRole("heading", { name: "Home Budgeter" })).toBeInTheDocument();
});
