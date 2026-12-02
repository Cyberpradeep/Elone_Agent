import type { RequiredTool, ToolRow } from "../api/types";
import { Badge } from "./Badge";

interface Props {
  required: RequiredTool[] | null;
  registry: ToolRow[] | null;
  error: string | null;
}

export function ToolsTab({ required, registry, error }: Props) {
  return (
    <section aria-label="Tools">
      {error && (
        <p role="alert" className="error-text">
          Could not load tools: {error}
        </p>
      )}
      <h3>Tools this issue needs</h3>
      {required && required.length === 0 && <p className="muted">No plan yet, so no tools are required.</p>}
      {required && required.length > 0 && (
        <table className="data-table">
          <thead>
            <tr>
              <th>Step</th>
              <th>Tool</th>
              <th>Operation</th>
              <th>Available</th>
              <th>Detail</th>
            </tr>
          </thead>
          <tbody>
            {required.map((r) => (
              <tr key={r.step_number}>
                <td>{r.step_number}</td>
                <td className="mono">{r.tool_name}</td>
                <td className="mono">{r.operation}</td>
                <td>
                  <Badge value={r.status} />
                </td>
                <td>
                  {r.message}
                  {r.missing_scopes.length > 0 && <> (missing: {r.missing_scopes.join(", ")})</>}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      <h3>Tool registry</h3>
      <p className="muted">The engine can only call these registered tools and operations.</p>
      {registry?.map((tool) => (
        <details key={tool.tool_name} className="tool-card" open={!tool.installed || !tool.healthy}>
          <summary>
            <span className="mono">{tool.tool_name}</span> <span className="muted">v{tool.version}</span>{" "}
            <Badge value={tool.installed ? (tool.healthy ? "AVAILABLE" : "TOOL_DISCONNECTED") : "TOOL_MISSING"} />
            <span className="muted"> {tool.description}</span>
          </summary>
          <table className="data-table">
            <thead>
              <tr>
                <th>Operation</th>
                <th>Kind</th>
                <th>Risk</th>
                <th>Scopes</th>
                <th>Authorised</th>
              </tr>
            </thead>
            <tbody>
              {tool.operations.map((op) => (
                <tr key={op.name}>
                  <td className="mono">{op.name}</td>
                  <td>{op.read_only ? "read-only" : "changes state"}</td>
                  <td>L{op.base_risk}</td>
                  <td className="mono">{op.required_scopes.join(", ")}</td>
                  <td>
                    <Badge value={op.authorised ? "AVAILABLE" : "TOOL_NOT_AUTHORISED"} label={op.authorised ? "yes" : "no"} />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </details>
      ))}
    </section>
  );
}
