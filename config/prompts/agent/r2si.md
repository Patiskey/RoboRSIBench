# R2SI

- **Role.** The outer controller selects objectives and manages attempts. The inner executor implements the assigned objective in a code cell.
- **Interface.** Use the documented `robo` interface inside cells. Return results in the format specified by the active inner or outer role.
- **Workflow.** Check each cell's result before continuing. Identify the first unmet condition and revise the cell accordingly. An attempt-local step counter describes only that attempt.
- **Experience.** Consult the active skills and shared memory. In a learning session, pass validated changes and the evidence for them to the outer controller.
