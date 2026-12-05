import random
import unittest
import numpy as np
import torch

from app.workload.job_model import Job
from app.workload.workload_generator import WorkloadGenerator
from app.simulation.resource_manager import ClusterResourceState
from app.algorithms.reinforcement_learning.environment import RLSchedulingEnv
from app.algorithms.reinforcement_learning.q_learning import QLearningScheduler
from app.algorithms.reinforcement_learning.dqn import DQNScheduler
from app.evaluation.metrics import PerformanceEvaluator


def _seed_everything(seed: int):
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)


class TestRLActionMaskingAndIntegrity(unittest.TestCase):
    """Regression suite for RL action masking, enhanced state, and evaluation integrity."""

    def setUp(self):
        self.cluster = ClusterResourceState(total_cpu=8, total_memory_mb=8192.0, total_gpu=2)

    def test_01_valid_action_mask_excludes_out_of_bounds_and_infeasible(self):
        jobs = [
            Job(job_id="J1", arrival_time=0.0, cpu_cores=6, memory_mb=2048, gpu_units=0, runtime=10.0, deadline=20.0),
            Job(job_id="J2", arrival_time=0.0, cpu_cores=4, memory_mb=2048, gpu_units=0, runtime=10.0, deadline=20.0),
            Job(job_id="J3", arrival_time=0.0, cpu_cores=2, memory_mb=2048, gpu_units=0, runtime=10.0, deadline=20.0),
        ]
        env = RLSchedulingEnv(jobs, self.cluster, max_action_slots=5)
        # Initially: 3 jobs in queue, all feasible individually; event_priority_queue is empty
        mask0 = env.get_valid_action_mask()
        self.assertEqual(mask0.tolist(), [True, True, True, False, False, False])

        # Schedule J1 (6 cores) -> 2 cores remain; J2 (4 cores) is now infeasible, J3 (2 cores) is feasible;
        # completion event for J1 is in event_priority_queue so WAIT (idx 5) becomes True
        _, _, done, _ = env.step(0)
        self.assertFalse(done)
        mask1 = env.get_valid_action_mask()
        self.assertEqual(mask1.tolist(), [False, True, False, False, False, True])

    def test_02_invalid_actions_rejected_without_state_corruption(self):
        jobs = [
            Job(job_id="J1", arrival_time=0.0, cpu_cores=6, memory_mb=2048, gpu_units=0, runtime=10.0, deadline=20.0),
            Job(job_id="J2", arrival_time=0.0, cpu_cores=4, memory_mb=2048, gpu_units=0, runtime=10.0, deadline=20.0),
        ]
        env = RLSchedulingEnv(jobs, self.cluster, max_action_slots=5)
        # Out-of-bounds queue slot (index 4 when queue has 2 jobs)
        _, reward_oob, done_oob, info_oob = env.step(4)
        self.assertTrue(info_oob["invalid_action"])
        self.assertLess(reward_oob, 0.0)
        self.assertFalse(done_oob)
        self.assertEqual(len(env.simulator.waiting_queue), 2)

        # Invalid WAIT when event queue is empty
        _, reward_wait, done_wait, info_wait = env.step(5)
        self.assertTrue(info_wait["invalid_action"])
        self.assertLess(reward_wait, 0.0)
        self.assertFalse(done_wait)

        # Schedule J1 (6 cores), then try infeasible J2 (now index 0, needs 4 cores while 2 remain)
        env.step(0)
        _, reward_inf, _, info_inf = env.step(0)
        self.assertTrue(info_inf["invalid_action"])
        self.assertLess(reward_inf, 0.0)
        self.assertEqual(env.simulator.cluster.allocated_cpu, 6)

    def test_03_infinite_wait_prevention_and_empty_event_queue(self):
        # All jobs arrive at t=0; once idle, event_priority_queue is empty -> WAIT must be masked False
        jobs = [
            Job(job_id=f"J{i}", arrival_time=0.0, cpu_cores=2, memory_mb=1024, gpu_units=0, runtime=5.0, deadline=20.0)
            for i in range(6)
        ]
        for state_mode in ("aggregate", "enhanced"):
            with self.subTest(state_mode=state_mode):
                ql = QLearningScheduler(episodes=5, state_mode=state_mode, use_action_masking=True)
                # Force Q-table to prefer WAIT (action 5) everywhere; mask must block WAIT when invalid
                ql.q_table[(0, 0, 0, 0, 0, 0)] = np.array([0.0, 0.0, 0.0, 0.0, 0.0, 100.0], dtype=np.float32)
                completed, _ = ql.evaluate_policy(jobs, self.cluster, max_steps=50)
                self.assertEqual(len(completed), 6)

    def test_04_permanently_infeasible_jobs_and_terminal_states(self):
        jobs = [
            Job(job_id="BAD_CPU", arrival_time=0.0, cpu_cores=16, memory_mb=1024, gpu_units=0, runtime=5.0, deadline=10.0),
            Job(job_id="BAD_MEM", arrival_time=2.0, cpu_cores=2, memory_mb=16384, gpu_units=0, runtime=5.0, deadline=10.0),
            Job(job_id="BAD_GPU", arrival_time=4.0, cpu_cores=2, memory_mb=1024, gpu_units=4, runtime=5.0, deadline=10.0),
            Job(job_id="GOOD", arrival_time=6.0, cpu_cores=4, memory_mb=2048, gpu_units=1, runtime=5.0, deadline=20.0),
        ]
        for Cls in (QLearningScheduler, DQNScheduler):
            with self.subTest(cls=Cls.__name__):
                agent = Cls(episodes=4, state_mode="enhanced", use_action_masking=True)
                res = agent.train(jobs, self.cluster)
                completed_ids = [j.job_id for j in res["best_completed_jobs"]]
                self.assertEqual(completed_ids, ["GOOD"])

        # Simultaneous all-infeasible workload is immediately terminal on reset
        all_bad = [jobs[0], Job(job_id="BAD2", arrival_time=0.0, cpu_cores=2, memory_mb=16384, gpu_units=0, runtime=5.0, deadline=10.0)]
        env = RLSchedulingEnv(all_bad, self.cluster)
        self.assertTrue(env.is_terminal())
        self.assertFalse(np.any(env.get_valid_action_mask()))
        self.assertEqual(len(env.simulator.rejected_jobs), 2)

    def test_05_capacity_constraints_never_exceeded_across_schedule(self):
        cluster_cfg = {"cpu_cores": 40, "memory_gb": 256, "gpu_units": 8}
        cluster = ClusterResourceState(total_cpu=40, total_memory_mb=256 * 1024.0, total_gpu=8)
        train_jobs = WorkloadGenerator.generate_scenario("HEAVY", 25, seed=10101)
        test_jobs = WorkloadGenerator.generate_scenario("HEAVY", 25, seed=101)

        for Cls in (QLearningScheduler, DQNScheduler):
            for mode in ("aggregate", "enhanced"):
                with self.subTest(cls=Cls.__name__, mode=mode):
                    _seed_everything(10)
                    agent = Cls(episodes=6, state_mode=mode, use_action_masking=True)
                    agent.train(train_jobs, cluster)
                    completed, _ = agent.evaluate_policy(test_jobs, cluster, max_steps=500)
                    self.assertEqual(len(completed), 25)

                    # Verify CPU, RAM, GPU usage never exceeds cluster capacity at any start/finish event
                    timepoints = sorted({t for j in completed for t in (j.start_time, j.finish_time)})
                    for t in timepoints:
                        active = [j for j in completed if j.start_time <= t < j.finish_time]
                        self.assertLessEqual(sum(j.cpu_cores for j in active), cluster_cfg["cpu_cores"])
                        self.assertLessEqual(sum(j.memory_mb for j in active), cluster_cfg["memory_gb"] * 1024.0)
                        self.assertLessEqual(sum(j.gpu_units for j in active), cluster_cfg["gpu_units"])
                    for j in completed:
                        self.assertGreaterEqual(j.start_time, j.arrival_time)
                        self.assertAlmostEqual(j.finish_time, j.start_time + j.runtime, places=4)
                        self.assertAlmostEqual(j.waiting_time, round(j.start_time - j.arrival_time, 2), places=2)

    def test_06_deterministic_seeded_execution_and_held_out_eval(self):
        cluster = ClusterResourceState(total_cpu=40, total_memory_mb=256 * 1024.0, total_gpu=8)
        train_jobs = WorkloadGenerator.generate_scenario("MEDIUM", 15, seed=10101)
        test_jobs = WorkloadGenerator.generate_scenario("MEDIUM", 15, seed=101)

        for Cls in (QLearningScheduler, DQNScheduler):
            for mode in ("aggregate", "enhanced"):
                with self.subTest(cls=Cls.__name__, mode=mode):
                    _seed_everything(42)
                    a1 = Cls(episodes=5, state_mode=mode, use_action_masking=True)
                    a1.train(train_jobs, cluster)
                    c1, r1 = a1.evaluate_policy(test_jobs, cluster, max_steps=500)

                    _seed_everything(42)
                    a2 = Cls(episodes=5, state_mode=mode, use_action_masking=True)
                    a2.train(train_jobs, cluster)
                    c2, r2 = a2.evaluate_policy(test_jobs, cluster, max_steps=500)

                    self.assertEqual([j.job_id for j in c1], [j.job_id for j in c2])
                    self.assertEqual([j.start_time for j in c1], [j.start_time for j in c2])
                    self.assertAlmostEqual(r1, r2, places=6)

    def test_07_no_training_schedule_substitution_and_completion_accounting(self):
        cluster = ClusterResourceState(total_cpu=40, total_memory_mb=256 * 1024.0, total_gpu=8)
        jobs = WorkloadGenerator.generate_scenario("LIGHT", 10, seed=101)
        ql = QLearningScheduler(episodes=3, state_mode="aggregate", use_action_masking=True)
        # Artificially limit max_steps=2 so rollout cannot complete all 10 jobs; must NOT substitute a training schedule
        incomplete, _ = ql.evaluate_policy(jobs, cluster, max_steps=2)
        self.assertLess(len(incomplete), len(jobs))

        schedule_dicts = [
            {
                "job_id": j.job_id,
                "finish_time": j.finish_time,
                "waiting_time": j.waiting_time,
                "cpu_cores": j.cpu_cores,
                "memory_mb": j.memory_mb,
                "gpu_units": j.gpu_units,
                "runtime": j.runtime,
                "sla_status": "VIOLATED" if j.sla_violated else "MET",
                "deadline": j.deadline,
            }
            for j in incomplete
        ]
        metrics = PerformanceEvaluator.calculate_metrics(
            schedule_dicts,
            {"cpu_cores": 40, "memory_gb": 256, "gpu_units": 8},
            total_jobs=len(jobs),
            rejected_count=0,
        )
        self.assertEqual(metrics["unresolved_count"], len(jobs) - len(incomplete))
        self.assertEqual(
            metrics["sla_failure_count_including_unresolved"],
            metrics["sla_violation_count"] + metrics["unresolved_count"],
        )
        self.assertGreater(metrics["sla_failure_rate_including_unresolved"], metrics["sla_violation_rate"])


if __name__ == "__main__":
    unittest.main()
