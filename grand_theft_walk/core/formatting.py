"""Compact durations for viewer-facing time text."""

import math


def duration_text(seconds):
    remaining = max(0, math.ceil(seconds))
    hours, remaining = divmod(remaining, 3600)
    minutes, seconds = divmod(remaining, 60)
    return ''.join(f'{value}{unit}' for value, unit in
                   ((hours, 'h'), (minutes, 'm'), (seconds, 's')) if value) or '0s'
