import { Component, type ReactNode } from "react";
import { Badge } from "./Badge";

export function LoadError({ what, message }: { what: string; message: string }) {
  return (
    <p className="error">
      <Badge status="failed" /> Could not load {what}: {message}
    </p>
  );
}

interface ErrorBoundaryProps {
  what: string;
  children: ReactNode;
}

export class ErrorBoundary extends Component<ErrorBoundaryProps, { message: string | null }> {
  override state: { message: string | null } = { message: null };

  static getDerivedStateFromError(error: Error) {
    return { message: error.message };
  }

  override render() {
    const { what, children } = this.props;

    return this.state.message === null ? children : <LoadError what={what} message={this.state.message} />;
  }
}
