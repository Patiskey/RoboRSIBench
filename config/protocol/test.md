# Evaluation Protocol (Test / Unseen Mode)

## 1. Environment and Task
- **Simulation Environment**: The current environment is **RoboEvolve**, a robotics simulation environment covering both mobile manipulation and fixed-base manipulation.
- **Primitives and Prior Experience**: Before executing any physical action, carefully read `primitives.md` (and the provided scene/robot guide) to understand available primitive tools. If frozen experience from the training phase (such as a skill library, lessons, or memory) is loaded in the environment, read it first and reuse it appropriately for the current task.
- **Current Task**: `{task_name}`
- **Task Instruction**: `{task_instruction}`
- **Task Reference Images**: Some tasks provide public reference images. See @<workspace>/prompts/instruction.md for current paths under `resources/`. Inspect the reference images when provided and compare them with live camera observations. Ground object identity, poses, and completion in the current scene. Use live observations when the task supplies no references.

## 2. Evaluation Objective
- You are in the **Test (Formal Evaluation) phase**; the current task may be an unseen composition or variant.
- Your objective is to make full use of the available primitive tools and frozen experience to **accurately and reliably fulfill all task requirements** within the given step budget, while minimizing action steps and token consumption.

## 3. Step Budget and Single-Attempt Rules
- **Step Limit**: The maximum simulation action step (`step`) budget for this task is **`{max_steps}` steps**.
- **No Resets**: `reset()` is **NOT provided** in Test mode. Each episode allows **ONLY 1 execution attempt**, and all physical actions are irreversible. Inspect observations carefully and decide cautiously before critical actions.
- **Read-Only Experience**: Any experience files transferred from the training phase are strictly **read-only** in Test mode; you must NOT modify them or write back new experience across episodes.

## 4. Observation and Zero-Verifier-Feedback Rules
- Throughout the Test phase, the environment provides **ZERO feedback** on task success, stage progress scores, or verifier outcomes, and the environment will **NOT** automatically terminate the episode when the task is achieved.
- You must rely exclusively on real robot public observations (camera images, depth if permitted, proprioception, and primitive execution return statuses) to self-verify that every requirement in the task instruction has been stably achieved.

## 5. Episode Termination and Completion Declaration Rules

- **Submit `done` or `give_up`** using the documented interface. Use `done` only when public observations support all requirements. Use `give_up` if you abandon the seed. The first accepted declaration ends the attempt. Test rejects Playground `finish` and `reset`.
- **At the action limit.** The host freezes the final public observation and opens a read-only review for any time remaining, up to the configured review window. The seed's wall deadline also applies during review. Inspect the final observation and declare before the host closes the seed.
- **Scoring.** Autonomous completion requires your explicit `done` and a passing Check on the terminal scene.

## 6. Behavioral Boundaries
- You may ONLY solve the task using public observations and primitives declared in `primitives.md`; it is strictly prohibited to attempt reading simulator internal state, hidden ground-truth object poses, verifier source code, expert trajectories, or other evaluation records.
