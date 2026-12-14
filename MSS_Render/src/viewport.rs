//! Coordinate mapping for displayed content, independent of renderer and OS.

/// A finite, nonempty rectangle with half-open bounds.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Rect {
    origin: [f64; 2],
    extent: [f64; 2],
}

impl Rect {
    /// Returns `None` for invalid, empty, or unrepresentable bounds.
    pub fn new(origin: [f64; 2], extent: [f64; 2]) -> Option<Self> {
        (0..2)
            .all(|axis| {
                let end = origin[axis] + extent[axis];
                origin[axis].is_finite()
                    && extent[axis].is_finite()
                    && end.is_finite()
                    && end > origin[axis]
            })
            .then_some(Self { origin, extent })
    }

    fn contains(self, point: [f64; 2]) -> bool {
        (0..2).all(|axis| (0.0..self.extent[axis]).contains(&(point[axis] - self.origin[axis])))
    }

    fn map(self, point: [f64; 2], target: Self) -> Option<[f64; 2]> {
        if !self.contains(point) {
            return None;
        }
        let mapped = std::array::from_fn(|axis| {
            target.origin[axis]
                + (point[axis] - self.origin[axis]) / self.extent[axis] * target.extent[axis]
        });
        target.contains(mapped).then_some(mapped)
    }
}

/// Maps one displayed rectangle to a logical rectangle, allowing independent axis scales.
///
/// The logical origin can describe a scrolled content region. Neither coordinate system
/// implies physical screen pixels, device DPI, or document layout.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct ViewportTransform {
    view: Rect,
    content: Rect,
}

impl ViewportTransform {
    pub const fn new(view: Rect, content: Rect) -> Self {
        Self { view, content }
    }

    /// Maps a displayed point only when it is also inside the visible clip.
    pub fn view_to_content(self, point: [f64; 2], clip: Rect) -> Option<[f64; 2]> {
        if !clip.contains(point) {
            return None;
        }
        self.view.map(point, self.content)
    }

    /// Maps a logical point into the displayed rectangle, without clipping.
    pub fn content_to_view(self, point: [f64; 2]) -> Option<[f64; 2]> {
        self.content.map(point, self.view)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn maps_with_offset_and_scaling_in_both_directions() {
        let view = Rect::new([100.0, 40.0], [400.0, 200.0]).unwrap();
        let content = Rect::new([20.0, 30.0], [100.0, 400.0]).unwrap();
        let transform = ViewportTransform::new(view, content);
        assert_eq!(
            transform.view_to_content([300.0, 90.0], view),
            Some([70.0, 130.0])
        );
        assert_eq!(
            transform.content_to_view([70.0, 130.0]),
            Some([300.0, 90.0])
        );
    }

    #[test]
    fn rejects_clipped_points_boundaries_and_nonfinite_geometry() {
        let view = Rect::new([10.0, 10.0], [20.0, 20.0]).unwrap();
        let clip = Rect::new([10.0, 10.0], [10.0, 10.0]).unwrap();
        let transform = ViewportTransform::new(view, view);
        assert_eq!(
            transform.view_to_content([10.0, 10.0], clip),
            Some([10.0, 10.0])
        );
        assert_eq!(transform.view_to_content([20.0, 10.0], clip), None);
        assert_eq!(transform.view_to_content([30.0, 10.0], view), None);
        assert_eq!(transform.view_to_content([f64::NAN, 10.0], view), None);
        assert!(Rect::new([0.0, 0.0], [10.0, 0.0]).is_none());
        assert!(Rect::new([0.0, 0.0], [10.0, f64::INFINITY]).is_none());
    }
}
