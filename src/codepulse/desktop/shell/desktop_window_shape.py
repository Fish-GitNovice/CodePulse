"""Shared antialiased outer corners for the window and its startup renderer."""
from __future__ import annotations

from codepulse.desktop.theme.desktop_ui import snap_frame as snap_frame
from codepulse.desktop.theme.desktop_window_geometry import (
    ANIMATION_BORDER_COLOR as ANIMATION_BORDER_COLOR,
    MAIN_PANEL_MARGIN as MAIN_PANEL_MARGIN,
    MAIN_PANEL_RADIUS as MAIN_PANEL_RADIUS,
    WINDOW_BORDER_THICKNESS as WINDOW_BORDER_THICKNESS,
    WINDOW_FRAME_LOGICAL_THICKNESS as WINDOW_FRAME_LOGICAL_THICKNESS,
    WINDOW_RADIUS as WINDOW_RADIUS,
    _align_hole_to_frame as _align_hole_to_frame,
    _outside_corners as _outside_corners,
    clear_window_corners as clear_window_corners,
    inset_outside_corners as inset_outside_corners,
    paint_bevel_card as paint_bevel_card,
    paint_crisp_card as paint_crisp_card,
    paint_inset_frame as paint_inset_frame,
    paint_window_edge as paint_window_edge,
    paint_window_frame as paint_window_frame,
    painter_scale as painter_scale,
    snap_device_rect as snap_device_rect,
    snap_inside_frame as snap_inside_frame,
    window_edge_path as window_edge_path,
    window_frame_thickness as window_frame_thickness,
)
