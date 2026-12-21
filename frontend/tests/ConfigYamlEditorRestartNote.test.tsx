import { describe, expect, it } from 'vitest';
import { withRestartNote } from '../src/features/system/ConfigYamlEditor';

// WB-01 Q1b-D01 (d): Beets reads config.yaml only when Web Manager starts, so a save must say how to apply it.
describe('withRestartNote', () => {
  it('appends the server restart instruction', () => {
    const msg = withRestartNote('Saved config.yaml.', {
      ok: true,
      restart_required: true,
      message: 'Restart Web Manager to apply it (Restart app in the top-right menu, or restart the container).',
    });
    expect(msg).toBe('Saved config.yaml. Restart Web Manager to apply it (Restart app in the top-right menu, or restart the container).');
  });

  it('leaves the message alone when no restart is required', () => {
    expect(withRestartNote('Saved config.yaml.', { ok: true })).toBe('Saved config.yaml.');
  });
});
