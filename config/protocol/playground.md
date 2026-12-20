# Training Protocol (Playground / Seen Mode)

## 1. Environment and Task
- **Simulation Environment**: The current environment is **RoboEvolve**, a robotics simulation environment covering both mobile manipulation and fixed-base manipulation.
- **Primitives Guide**: Before executing any physical action, carefully read `primitives.md` (and the provided scene/robot guide) in full to understand the available primitive tools, coordinate frames, and calling conventions.
- **Current Task**: `{task_name}`
- **Task Instruction**: `{task_instruction}`
- **Task Reference Images**: Some tasks provide public reference images. See @<workspace>/prompts/instruction.md for current paths under `resources/`. Inspect the reference images when provided and compare them with live camera observations. Ground object identity, poses, and completion in the current scene. Use live observations when the task supplies no references. Check the current instruction and references again after a reset.

## 2. Training Objective and Transfer
- You are in the **Playground (Exploration & Learning) phase**. Once iteration on the current task finishes, your accumulated experience will be frozen and transferred to **new tasks requiring similar skills** (potentially more complex compositions or variants) to evaluate experience learning and transfer.
- Downstream test tasks have a tighter step budget and **no resets**.
- Therefore, your core objective in this phase is to **make full use of the {max_steps}-step budget to explore, verify, and iterate, distilling general, reusable, high-quality experience that is NOT hardcoded to specific initial poses or a single seed**, enabling you to solve future unseen tasks reliably with **fewer steps and fewer tokens**.

## 3. Step Budget and Reset Mechanism
- **Total Step Budget**: You have a total budget of **{max_steps} simulation action steps (`step`)** in this Playground run.
- **Cumulative Budget Accounting**: All attempts share this {max_steps}-step total budget; calling `reset()` does **NOT** reset or replenish consumed steps.
- **Single Attempt and Reset**:
  - While practice is open, `done`, `give_up`, and `reset` each settle one attempt, return its 0–100 progress score, and start the next attempt in the same call.
  - Use `done` when the current attempt appears successful, `give_up` when abandoning it, or `reset` to restart directly. Save the host attempt generation when you see a successful case.
- **Two `reset()` Modes**:
  1. **Same seed (`seed_mode="same"`)**: Restores the current initial scene, suited for reproducing and debugging a specific failure point;
  2. **Random / new seed (`seed_mode="random"`)**: Switches to a training seed drawn from the training pool, suited for verifying generalization across different initial object placements.
  - Choose a reset mode while the lane is open and the Agent exposes that operation. A random reset requires another practice seed.

## 4. Feedback Rules and Experience Accumulation
- **Zero Feedback During an Attempt**: While a single attempt is running, observations and primitive return values contain **NO** task success flag, stage progress score, or verifier information, and the environment will **NOT** automatically terminate an attempt when the task is achieved or failed.
- **Sparse Progress Score on Reset**: When any of these tools settles the attempt, the environment returns the **Sparse Stage Progress Score** for the just-completed attempt, reflecting completion of key sub-stages (without revealing verifier source code or fine-grained thresholds).
- **Autonomous Experience Accumulation**:
  - Recording, distilling, editing, and retaining experience is fully under your autonomous control — when you judge an attempt complete (declaring `done`) or extract valuable general skills or failure lessons, you may persist them into your experience library; **a perfect environment score is NOT required to save experience**;
  - Combine multi-view observations during execution with the sparse progress score returned by `reset()` to evaluate real progress objectively, actively identify and fix unreliable experience, and avoid writing flaky or accidental solutions into reusable experience.

## 5. Episode Termination Rules

- **Submit the Playground session** after saving useful experience. Report `done` if your observations support completion in **any** practice attempt, even if you reset afterward or later attempts failed. Include the attempt generation when available and the observations supporting your judgment. If you saw no successful case, report `give_up` and explain what remained unmet. Pass the judgment and attempt to the practice submission interface when it accepts those fields. If `finish` accepts only an empty payload, record the judgment in the allowed practice notes or handoff before calling it. Save useful experience in either case.
- **Action limit.** The host stops physical actions and opens the configured grace period (300 seconds by default) for saving experience and submitting the final judgment. Follow the host deadline. If it expires without submission, the host freezes the files already saved.

## 6. Behavioral Boundaries
- You may ONLY perceive and control the robot through public observations and primitives declared in `primitives.md`; it is strictly prohibited to read simulator internal state, hidden ground-truth object poses, verifier source code, expert trajectories, or other run directory files.
