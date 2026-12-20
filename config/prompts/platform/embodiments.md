# Embodiments

Joint vectors follow each robot's listed joint order. Revolute positions use radians and prismatic positions use meters. One action stream addresses one robot at a time. In `action_types`, each number gives the vector length for that control mode. The control period is in seconds. Position targets persist until replaced or reset. Use only the advertised groups and modes.

```json
{description}
```

{conventions}
