# The re-read hook

`hooks/essence-reread.py` puts one chosen landscape back in front of the agent at set points of a session. That landscape holds the person's action rules: how the person wants the agent to act, in short lines. The hook is optional and off until you turn it on.

## What it does

It prints the landscape, with a one-line header, at four points:

1. At session start.
2. After a compaction.
3. The first time the context window passes 33 percent full.
4. The first time the context window passes 66 percent full.

Claude Code adds what the hook prints to the agent's context. A compaction empties the window, so the two marks can fire again after one. Each mark fires once per compaction. If one step crosses both marks, one print covers both.

## Why

A rule read at the start of a session fades. Hours later, the agent's context holds hundreds of thousands of tokens of newer work, and the rules sit far back in it. The agent acts by what is near and fresh. Re-reading the rules at a third and at two thirds of the window puts them back near the front before they fade, without filling the context with copies on every prompt.

## How it measures the window

Hooks do not get the context percentage. So on each prompt the hook reads the new lines of the session transcript and takes the token count from the newest assistant entry of the main conversation (input, cache read and cache creation tokens). Sub-agent entries do not count.

The window is 200,000 tokens, or 1,000,000 when the model id ends in `[1m]`, when the count in this transcript ever passed 200,000, or when the same model passed 200,000 in an earlier transcript. If the hook learns part-way through that the window is 1M, marks that fired under the 200k guess and are not reached under 1M are cleared. `ESSENCE_REREAD_WINDOW` sets the window and skips the guess.

## Output size

Claude Code caps hook output at 10,000 characters. Longer output is moved to a file, and the agent sees only a short preview. So when the header and the landscape together would pass `ESSENCE_REREAD_MAX_CHARS` (9500 by default), the hook prints the header and one line that tells the agent to read the whole file with the Read tool. Keep the action rules short enough to print. That is the better shape anyway.

## Settings

Environment variables, set in the `env` block of `~/.claude/settings.json` or in front of the hook command.

| Variable                   | Default                                   | What it does                                                                                                                   |
| -------------------------- | ----------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| `ESSENCE_REREAD_FILE`      | `$ESSENCE_DIR/landscapes/action-rules.md` | the landscape to re-read                                                                                                       |
| `ESSENCE_REREAD_MARKS`     | `33,66`                                   | the marks, in percent of the window: whole numbers from 1 to 100, separated by commas or spaces. A bad value gives the default |
| `ESSENCE_REREAD_WINDOW`    | unset (the guess above)                   | the context window in tokens                                                                                                   |
| `ESSENCE_REREAD_MAX_CHARS` | `9500`                                    | the most the hook prints inline                                                                                                |
| `ESSENCE_DIR`              | `~/.claude/essence`                       | where the state file lives                                                                                                     |
| `ESSENCE_PERSON`           | `the person`                              | the name in the header                                                                                                         |

## Safety

- It fails open. Any error ends the hook quietly with exit code 0. It never blocks a prompt or a session start.
- A missing, empty, binary or unreadable landscape prints nothing.
- It never writes to the transcript or to the landscape.
- State: `$ESSENCE_DIR/reread-state.json` holds scan offsets, token counts, the marks fired and the models seen past 200k. No conversation text. It keeps at most 100 transcripts and is written atomically.
- Python 3 standard library only. No model, no network.

## Install

Write the landscape first: `~/.claude/essence/landscapes/action-rules.md`, or set `ESSENCE_REREAD_FILE` to the one you have. Then:

```bash
./install.sh --landscape-reread on
```

The installer copies the hook, adds its two entries to `~/.claude/settings.json` (with a backup), and runs `essence-reread.py learn` once. `learn` reads the newest 30 transcripts under `~/.claude/projects/` and remembers which models ran past 200,000 tokens, so the window guess is right from the first prompt. A later `./install.sh` without the option keeps the hook as it is.

By hand, copy the script and add these entries to `~/.claude/settings.json` (also in `examples/settings-hooks-reread.json`):

```bash
cp hooks/essence-reread.py ~/.claude/scripts/
chmod 700 ~/.claude/scripts/essence-reread.py
python3 ~/.claude/scripts/essence-reread.py learn
```

```json
{
  "hooks": {
    "SessionStart": [
      {
        "matcher": "startup|compact",
        "hooks": [
          {
            "type": "command",
            "command": "python3 ~/.claude/scripts/essence-reread.py start",
            "timeout": 5
          }
        ]
      }
    ],
    "UserPromptSubmit": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "python3 ~/.claude/scripts/essence-reread.py prompt",
            "timeout": 5
          }
        ]
      }
    ]
  }
}
```

Add them to the arrays you already have. Do not replace your other hooks. Start a new session to see the start print. An open session may need `/hooks` or a restart.

## Undo

```bash
./install.sh --landscape-reread off
```

It removes the two entries and keeps a backup of `settings.json`. By hand, delete the two entries that run `essence-reread.py`. The state file can go too: `rm ~/.claude/essence/reread-state.json`. `./install.sh --uninstall` removes the hook with the rest of Essence.

## Tests

`tests/test_reread.py` runs offline on invented transcripts in temporary folders: session start, after a compaction, each mark once, no second print for the same mark, several marks at once, the 1M window, a missing, empty, binary or huge file, bad input, bad settings, each setting, the installer option and an impersonal check over these files.
