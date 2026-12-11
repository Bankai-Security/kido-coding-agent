<?php

use App\UserRepository;
use PHPUnit\Framework\TestCase;

final class UserRepositoryTest extends TestCase
{
    public function testUnknownEmailReturnsNull(): void
    {
        $this->assertNull((new UserRepository(TestDatabase::pdo()))->findByEmail('nobody@example.com'));
    }
}
