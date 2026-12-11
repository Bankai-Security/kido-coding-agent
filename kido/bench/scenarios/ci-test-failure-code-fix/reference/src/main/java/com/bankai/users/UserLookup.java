package com.bankai.users;

import java.sql.Connection;
import java.sql.PreparedStatement;
import java.sql.ResultSet;
import java.sql.SQLException;

public class UserLookup {
    private final Connection connection;

    public UserLookup(Connection connection) {
        this.connection = connection;
    }

    public String findName(String id) throws SQLException {
        try (PreparedStatement statement = connection.prepareStatement("SELECT name FROM users WHERE id = ?")) {
            statement.setString(1, id);
            ResultSet rs = statement.executeQuery();
            return rs.next() ? rs.getString("name") : null;
        }
    }
}
