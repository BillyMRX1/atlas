---
name: reproduce-a-bug
description: Use when a defect is reported but its cause is unknown, or a fix needs a failing test first. Turns a report into a minimal, repeatable case.
---

# Reproduce a bug

1. **Collect.** Write down the expected result, the actual result, the version, and the exact steps or input. Mark each item as reported or observed by you.
2. **Repeat.** Follow the steps unchanged. If it does not happen, vary one thing at a time: data, configuration, version, timing, order.
3. **Reduce.** Remove steps and input while the fault remains. Stop when removing anything makes it disappear.
4. **Locate.** Compare the smallest failing case with the closest working one. The difference is where to look.
5. **Fix it in a test.** Write a test that fails now for the reported reason, not for a different one.

Report the minimal case, how often it fails (for example 5 of 5), the test, and what is still a guess. If you could not reproduce it, list what you tried; do not propose a fix as if you had.
