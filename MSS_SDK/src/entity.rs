//! Typed identifiers for entities owned by an app-local registry.

use std::{
    collections::BTreeMap,
    fmt,
    hash::{Hash, Hasher},
    marker::PhantomData,
    num::NonZeroU64,
    sync::atomic::{AtomicU64, Ordering},
};

static LAST_ID: AtomicU64 = AtomicU64::new(0);

/// A process-local identifier meaningful only in the registry that issued it.
///
/// The numeric value is never recycled in this process. It is not a persistent
/// document ID, a revision, an MSS App ID, or proof of authorization.
///
/// ```compile_fail
/// use mss_sdk::entity::EntityRegistry;
/// let mut documents = EntityRegistry::default();
/// let id = documents.insert(String::from("document")).unwrap();
/// let tabs = EntityRegistry::<u32>::default();
/// tabs.get(id); // The ID identifies a different kind of entity.
/// ```
pub struct EntityId<T> {
    serial: NonZeroU64,
    entity: PhantomData<fn() -> T>,
}

impl<T> EntityId<T> {
    /// Returns the nonzero process-local number for diagnostics or app evidence.
    pub fn get(self) -> u64 {
        self.serial.get()
    }
}

impl<T> Copy for EntityId<T> {}

impl<T> Clone for EntityId<T> {
    fn clone(&self) -> Self {
        *self
    }
}

impl<T> fmt::Debug for EntityId<T> {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_tuple("EntityId")
            .field(&self.serial)
            .finish()
    }
}

impl<T> fmt::Display for EntityId<T> {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        fmt::Display::fmt(&self.serial, formatter)
    }
}

impl<T> PartialEq for EntityId<T> {
    fn eq(&self, other: &Self) -> bool {
        self.serial == other.serial
    }
}

impl<T> Eq for EntityId<T> {}

impl<T> Hash for EntityId<T> {
    fn hash<H: Hasher>(&self, state: &mut H) {
        self.serial.hash(state);
    }
}

impl<T> PartialOrd for EntityId<T> {
    fn partial_cmp(&self, other: &Self) -> Option<std::cmp::Ordering> {
        Some(self.cmp(other))
    }
}

impl<T> Ord for EntityId<T> {
    fn cmp(&self, other: &Self) -> std::cmp::Ordering {
        self.serial.cmp(&other.serial)
    }
}

/// The process-local identifier space was exhausted without wrapping.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct IdExhausted;

impl fmt::Display for IdExhausted {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str("app-local entity ID space exhausted")
    }
}

impl std::error::Error for IdExhausted {}

/// A typed registry for values owned by one application component.
pub struct EntityRegistry<T> {
    entries: BTreeMap<NonZeroU64, T>,
}

impl<T> Default for EntityRegistry<T> {
    fn default() -> Self {
        Self {
            entries: BTreeMap::new(),
        }
    }
}

impl<T> EntityRegistry<T> {
    /// Inserts an entity with a fresh ID. Reopening an entity is a new insertion.
    pub fn insert(&mut self, value: T) -> Result<EntityId<T>, IdExhausted> {
        let previous = LAST_ID
            .fetch_update(Ordering::Relaxed, Ordering::Relaxed, |id| id.checked_add(1))
            .map_err(|_| IdExhausted)?;
        let serial = NonZeroU64::new(previous + 1).ok_or(IdExhausted)?;
        self.entries.insert(serial, value);
        Ok(EntityId {
            serial,
            entity: PhantomData,
        })
    }

    /// Resolves an ID only as long as it is present in its originating registry.
    pub fn get(&self, id: EntityId<T>) -> Option<&T> {
        self.entries.get(&id.serial)
    }

    /// Mutably resolves an ID only in its originating registry.
    pub fn get_mut(&mut self, id: EntityId<T>) -> Option<&mut T> {
        self.entries.get_mut(&id.serial)
    }

    /// Removes an entity. Its old ID cannot resolve to a later insertion.
    pub fn remove(&mut self, id: EntityId<T>) -> Option<T> {
        self.entries.remove(&id.serial)
    }

    /// Returns live entities in ascending ID order, which is insertion order.
    pub fn iter(&self) -> impl ExactSizeIterator<Item = (EntityId<T>, &T)> + '_ {
        self.entries.iter().map(|(&serial, value)| {
            (
                EntityId {
                    serial,
                    entity: PhantomData,
                },
                value,
            )
        })
    }

    /// Returns the number of live entities.
    pub fn len(&self) -> usize {
        self.entries.len()
    }

    /// Returns whether there are no live entities.
    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reopening_uses_a_fresh_id_and_rejects_the_stale_id() {
        let mut registry = EntityRegistry::default();
        let original = registry.insert(String::from("document")).unwrap();
        registry.get_mut(original).unwrap().push('!');
        let document = registry.remove(original).unwrap();
        let reopened = registry.insert(document).unwrap();
        assert!(original < reopened);
        assert_eq!(registry.get(original), None);
        assert_eq!(
            registry.get(reopened).map(String::as_str),
            Some("document!")
        );
    }

    #[test]
    fn ids_cannot_cross_registries_even_for_the_same_kind_of_entity() {
        let mut first = EntityRegistry::default();
        let mut second = EntityRegistry::default();
        let first_id = first.insert(1).unwrap();
        let second_id = second.insert(2).unwrap();
        assert_ne!(first_id, second_id);
        assert_eq!(first.get(second_id), None);
        assert_eq!(second.remove(first_id), None);
        assert_eq!(second.get(second_id), Some(&2));
    }

    #[test]
    fn live_entries_iterate_in_insertion_order_after_removal() {
        let mut registry = EntityRegistry::default();
        assert!(registry.is_empty());
        let first = registry.insert("first").unwrap();
        let removed = registry.insert("removed").unwrap();
        let last = registry.insert("last").unwrap();
        assert_eq!(registry.remove(removed), Some("removed"));

        assert_eq!(first.to_string(), first.get().to_string());
        assert_eq!(registry.len(), 2);
        assert!(!registry.is_empty());
        assert_eq!(registry.iter().len(), 2);
        assert_eq!(
            registry.iter().collect::<Vec<_>>(),
            vec![(first, &"first"), (last, &"last")]
        );
    }
}
