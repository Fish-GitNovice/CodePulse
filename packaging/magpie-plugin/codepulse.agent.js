// CodePulse (https://github.com/Fish-GitNovice/CodePulse) as a magpie agent.
//
// CodePulse keeps its model list in ~/.codepulse/config.yaml (or a project's
// .codepulse/config.yaml). That is a YAML list, and magpie's key-path writer
// only edits scalar keys in place, so the plugin hands magpie a small flat
// file of its own instead: ~/.codepulse/magpie.yaml, holding the model magpie
// picked, the gateway's address and CodePulse's own key. When CodePulse loads
// its model config it appends a "magpie" provider built from that file (see
// _apply_magpie_overlay in src/codepulse/config.py).
//
// Detection: CodePulse is "installed" when the codepulse command is on PATH
// or the ~/.codepulse folder exists (it does as soon as CodePulse has run).
export const agent = {
  id: "codepulse",
  name: "CodePulse",
  bin: "codepulse",
  dir: "~/.codepulse",
  config: "~/.codepulse/magpie.yaml",
  format: "yaml",
  model: "model",
  notice: "Restart CodePulse to use the new model.",
}

export function connect({ gateway }) {
  return {
    base_url: gateway.v1,
    api_key: gateway.key,
  }
}
