package com.bankai.users;

import static org.junit.jupiter.api.Assertions.assertNull;

import org.junit.jupiter.api.Test;

class UserRepositoryTest {
    @Test
    void unknownUserHasNoEmail() throws Exception {
        assertNull(new UserRepository(TestDatabase.connect()).findEmail("nobody"));
    }
}
