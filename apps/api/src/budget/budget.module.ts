import { Module } from '@nestjs/common';
import { InternalBudgetController } from '../internal/internal-budget.controller.js';
import { InternalTokenGuard } from '../internal/internal-token.guard.js';
import { BudgetService, type Clock, CLOCK } from './budget.service.js';

@Module({
  controllers: [InternalBudgetController],
  providers: [
    BudgetService,
    InternalTokenGuard,
    { provide: CLOCK, useValue: (() => new Date()) satisfies Clock },
  ],
  exports: [BudgetService],
})
export class BudgetModule {}
