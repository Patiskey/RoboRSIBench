# Training Protocol (Playground / Seen Mode)

## 1. Environment and Task
- **Simulation Environment**: The current environment is **RoboEvolve**, a robotics simulation environment covering both mobile manipulation and fixed-base manipulation.
- **Primitives Guide**: Before executing any physical action, carefully read `primitives.md` (and the provided scene/robot guide) in full to understand the available primitive tools, coordinate frames, and calling conventions.
- **Current Task**: `{task_name}`
- **Task Instruction**: `{task_instruction}`
- **Task Reference Images**: Some tasks provide public reference images. See @<workspace>/prompts/instruction.md for current paths under `resources/`. Inspect the reference images when provided and compare them with live camera observations. Ground object identity, poses, and completion in the current scene. Use live observations when the task supplies no references. Check the current instruction and references again at the start of every attempt.

## 2. Training Objective and Transfer
- You are in the **Playground (Exploration & Learning) phase**. Once iteration on the current task finishes, your accumulated experience will be frozen and transferred to **new tasks requiring similar skills** (potentially more complex compositions or variants) to evaluate experience learning and transfer.
- Downstream test tasks have a tighter step budget and **one attempt per seed**.
- Therefore, your core objective in this phase is to **make full use of the {max_steps}-step budget to explore, verify, and iterate, distilling general, reusable, high-quality experience that is NOT hardcoded to specific initial poses or a single seed**, enabling you to solve future unseen tasks reliably with **fewer steps and fewer tokens**.

## 3. Step budget and attempt settlement

All attempts share a total budget of {max_steps} action steps. Starting a new attempt preserves the remaining budget.

- Use `done` when public observations support completion. Record the generation of the supporting attempt.
- Use `give_up` when abandoning the current attempt.

Both declarations return the progress score for this attempt and automatically start the next one. Use `seed_mode="same"` to retry the initial scene or `seed_mode="random"` to draw a different seed when one is available.

## 4. Feedback Rules and Experience Accumulation
- **Zero Feedback During an Attempt**: While a single attempt is running, observations and primitive return values contain **NO** task success flag, stage progress score, or verifier information, and the environment will **NOT** automatically terminate an attempt when the task is achieved or failed.
- **Progress score after settlement**: When any of these tools settles the attempt, the environment returns the **Sparse Stage Progress Score** for the just-completed attempt, reflecting completion of key sub-stages (without revealing verifier source code or fine-grained thresholds).
- **Autonomous Experience Accumulation**:
  - Recording, distilling, editing, and retaining experience is fully under your autonomous control — when you judge an attempt complete (declaring `done`) or extract valuable general skills or failure lessons, you may persist them into your experience library; **a perfect environment score is NOT required to save experience**;
  - Combine multi-view observations during execution with the sparse progress score returned by `done` or `give_up` to evaluate real progress objectively, actively identify and fix unreliable experience, and avoid writing flaky or accidental solutions into reusable experience.

## 5. Episode Termination Rules

- **Submit the Playground session** after saving useful experience. Report `done` if your observations support completion in **any** Playground attempt, even if later attempts failed. Include the attempt generation when available and the observations supporting your judgment. If you saw no successful case, report `give_up` and explain what remained unmet. Submit the judgment with `finish` and include the supporting `generation` when citing an earlier attempt. Save useful experience in either case.
- **Action limit.** The host stops physical actions and opens the configured grace period (300 seconds by default) for saving experience and submitting the final judgment. Follow the host deadline. If it expires without submission, the host freezes the files already saved.

## 6. Behavioral Boundaries
- You may ONLY perceive and control the robot through public observations and primitives declared in `primitives.md`; it is strictly prohibited to read simulator internal state, hidden ground-truth object poses, verifier source code, expert trajectories, or other run directory files.
