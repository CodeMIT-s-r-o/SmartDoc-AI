import { Controller, HttpCode, Param, Post, UseGuards } from '@nestjs/common';
import { SkipThrottle } from '@nestjs/throttler';
import { Public } from '../auth/public.decorator.js';
import { BudgetService } from '../budget/budget.service.js';
import { uuidParam } from '../common/validation.js';
import { InternalTokenGuard } from './internal-token.guard.js';

/** For the Python worker: reservations are made and released by the API only (ADR-008). */
@Public()
@SkipThrottle()
@UseGuards(InternalTokenGuard)
@Controller('internal/reservations')
export class InternalBudgetController {
  constructor(private readonly budget: BudgetService) {}

  /** Idempotent: an unknown or already released reservation is also a 204. */
  @Post(':id/release')
  @HttpCode(204)
  async release(@Param('id', uuidParam('Reservation')) id: string): Promise<void> {
    await this.budget.release(id);
  }
}
