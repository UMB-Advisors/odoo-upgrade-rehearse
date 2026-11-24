# resource 20.0.1.1: data this migration removes on purpose

```yaml
removed:
  - table: resource_calendar_attendance
    where: "day_period = 'lunch'"
    reason: lunch breaks are not attendances in 20.0 (the gap between attendances)
```
