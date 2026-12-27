# ephios-deviations

Standalone **Deviation Reporting & Follow-Up** plugin for stock [ephios](https://ephios.de/) (`>=0.27`).

## Features

- **Deviation reporting & tracking**: Report incidents, equipment faults, HSE issues, near misses, or improvement suggestions with priority, status workflow (`Reported`, `Under review`, `In progress`, `Resolved`, `Closed`), due dates, assignees, and notification recipients.
- **Configurable categories (`DeviationType`)**: Manage categories under *Settings → Management → Deviation types* with custom badge colors (using stock `ephios.extra.colors` contrast calculation), default visibility/responsible groups, and per-category field visibility modes (`Hidden`, `Optional`, `Required`).
- **Role-based & object-level permissions**:
  - Any authenticated user can submit deviations and follow up on their own reports.
  - Per-category and per-deviation visibility (`visible_for`) and responsible groups (`responsible_groups`), plus global `Can view deviations` and `Can manage deviations` group permission fields.
- **Comments & standalone file attachments**: Attach files and photos when reporting a deviation or posting follow-up comments, served through permission-checked downloads (`as_attachment=True`) with automatic storage cleanup on deletion.
- **Notifications & overdue reminders**: Built-in ephios notification types for new deviations, assignments, watcher notifications, updates, and daily overdue reminders via `periodic_signal`.
- **Dashboard tiles, filtering & bulk actions**: Handler overview tiles (*Open*, *Overdue*, *Notifications*, *Unassigned*), multi-field filtering, and bulk assign/delete actions.
- **Generic subject linking & companion plugin support**: Link deviations to any Django model via a `GenericForeignKey` (`subject`) or free-text `reference` field, with automatic optional detection of companion plugins (`ephios-vehicles`, `ephios-resourcekits`) if installed and enabled.

## Installation

Install the package into your ephios environment:

```bash
pip install ephios-deviations
```

Run migrations:

```bash
python -m ephios migrate
```

Then enable **Deviation Reporting** under *Settings → General → Enabled plugins* in ephios.

## Configuration

1. **Permissions**: Assign *Can view deviations* and/or *Can manage deviations* to the relevant groups under *Management → Groups*.
2. **Categories**: Create categories under *Settings → Management → Deviation types* with default colors, visibility groups, responsible groups, and field modes.
3. **Programmatic reporting** (e.g. from companion plugins):

```python
from ephios_deviations.models import Deviation

deviation = Deviation.report(
    user,
    title="Broken radio",
    description="Does not power on.",
    subject=some_model_instance,  # optional GenericForeignKey target
    reference="Radio #3",         # optional standalone reference text
    type=category,                # optional DeviationType
)
```

## Compatibility

- Pure stock `ephios >= 0.27.0` (tested against `ephios==0.27.1`) with zero core modifications or external plugin dependencies.
- Python `>= 3.11`.

## License

MIT License.
