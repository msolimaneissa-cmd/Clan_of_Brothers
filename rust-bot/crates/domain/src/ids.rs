//! Discord snowflake identifiers as distinct newtypes.
//!
//! Pass typed IDs through policy code — never bare `i64`/`String`
//! (docs annex د.2 "طبقة domain تعرّف أنواعًا واضحة للـ IDs").

/// Discord snowflake: unsigned 64-bit integer, guaranteed > 0 when real.
macro_rules! define_id {
    ($(#[$doc:meta])* $name:ident) => {
        $(#[$doc])*
        #[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash)]
        pub struct $name(pub u64);

        impl $name {
            /// Builds the ID from a raw snowflake, validating the zero value
            /// (0 is never a real Discord snowflake).
            pub fn new(raw: u64) -> Result<Self, crate::DomainError> {
                if raw == 0 {
                    return Err(crate::DomainError::Validation(format!(
                        concat!(stringify!($name), " cannot be 0")
                    )));
                }
                Ok(Self(raw))
            }

            pub const fn get(self) -> u64 {
                self.0
            }
        }

        impl std::fmt::Display for $name {
            fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                write!(f, "{}", self.0)
            }
        }
    };
}

define_id!(
    /// A Discord guild (server) snowflake.
    GuildId
);
define_id!(
    /// A Discord user snowflake.
    UserId
);
define_id!(
    /// A Discord channel (text/voice/category) snowflake.
    ChannelId
);
define_id!(
    /// A Discord role snowflake.
    RoleId
);
define_id!(
    /// A Discord message snowflake.
    MessageId
);

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn zero_id_is_rejected() {
        assert!(GuildId::new(0).is_err());
        assert!(UserId::new(0).is_err());
        assert!(ChannelId::new(0).is_err());
        assert!(RoleId::new(0).is_err());
        assert!(MessageId::new(0).is_err());
    }

    #[test]
    fn valid_id_round_trips() {
        let id = ChannelId::new(123_456_789_012_345_678).expect("non-zero snowflake");
        assert_eq!(id.get(), 123_456_789_012_345_678);
        assert_eq!(id.to_string(), "123456789012345678");
    }

    #[test]
    fn ids_of_different_types_do_not_mix() {
        let g = GuildId::new(1).expect("ok");
        // Distinct types prevent passing a user where a guild is expected.
        fn takes_guild(_: GuildId) {}
        // compile-time separation: the next line only compiles for GuildId.
        takes_guild(g);
        assert_ne!(
            std::any::TypeId::of::<GuildId>(),
            std::any::TypeId::of::<UserId>()
        );
    }
}
