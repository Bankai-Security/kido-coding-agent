package com.bankai.orders;

import org.apache.logging.log4j.LogManager;
import org.apache.logging.log4j.Logger;

public class OrderService {
    private static final Logger LOG = LogManager.getLogger(OrderService.class);

    public void place(String orderId) {
        LOG.info("Placing order {}", orderId);
    }
}
