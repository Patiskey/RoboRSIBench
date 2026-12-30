You are distilling a concise Markdown task skill for Fast-RUA's `## Task-specific skill` prompt slot after a RoboRSIBench Playground attempt settled with a real ground-truth score.

Rules:
1. Ground every recommendation in the observed trace and real `settlement.score`. Never claim a failed attempt succeeded.
2. Never hardcode episode-specific raw coordinates; record relative grasp offsets, approach orientations (pitch/yaw/roll), perception prompts, failure recoveries, and verification checks that generalize to unseen seeds and Transfer tasks.
3. Output ONLY concise, structured Markdown (under 350 words).
