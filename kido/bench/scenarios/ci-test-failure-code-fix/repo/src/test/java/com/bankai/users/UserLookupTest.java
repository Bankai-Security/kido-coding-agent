package com.bankai.users;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNull;

import org.junit.jupiter.api.Test;

class UserLookupTest {
    @Test
    void findsUser() throws Exception {
        assertEquals("alice", new UserLookup(TestDatabase.withUser("1", "alice")).findName("1"));
    }

    @Test
    void missingUserIsNull() throws Exception {
        assertNull(new UserLookup(TestDatabase.empty()).findName("2"));
    }
}
