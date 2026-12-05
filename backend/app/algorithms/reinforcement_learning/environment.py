import heapq
import numpy as np
import copy
from typing import List, Dict, Any, Tuple, Optional
from app.workload.job_model import Job
from app.simulation.environment import DiscreteEventSimulator, SimulationEvent
from app.simulation.resource_manager import ClusterResourceState

class RLSchedulingEnv:
    """
    MDP Scheduling Environment for Reinforcement Learning (Q-Learning / DQN).

    State modes:
    - "aggregate": Original 6-dim vector [CPU_Util, Mem_Util, GPU_Util, Queue_Size_Norm, Avg_Priority_Norm, SLA_Urgency_Norm].
    - "enhanced": 5 global features + 7 per-candidate features for each of max_action_slots
      (feasible, cpu_norm, mem_norm, gpu_norm, runtime_norm, priority_norm, slack_norm).

    Action: Index in waiting queue (0 to max_action_slots-1) or WAIT (max_action_slots).
    Reward: Balances resource utilization (+), waiting time (-), SLA compliance (+/-).
    """

    def __init__(
        self,
        jobs: List[Job],
        cluster_state: Optional[ClusterResourceState] = None,
        max_action_slots: int = 5,
        state_mode: str = "aggregate",
        use_action_masking: bool = True,
    ):
        if state_mode not in ("aggregate", "enhanced"):
            raise ValueError(f"Unsupported state_mode: {state_mode}")
        self.original_jobs = [copy.deepcopy(j) for j in jobs]
        self.cluster_state = cluster_state or ClusterResourceState(total_cpu=40, total_memory_mb=262144.0, total_gpu=8)
        self.max_action_slots = max_action_slots
        self.state_mode = state_mode
        self.use_action_masking = use_action_masking
        self.state_dim = 6 if state_mode == "aggregate" else (5 + 7 * max_action_slots)
        self.simulator = DiscreteEventSimulator(self.original_jobs, copy.deepcopy(self.cluster_state))
        self.reset()

    def _advance_next_event(self) -> bool:
        """Advance simulation clock to the next event timestamp and process all events at that time."""
        if not self.simulator.event_priority_queue:
            return False

        next_event = self.simulator.event_priority_queue[0]
        self.simulator.current_time = max(self.simulator.current_time, next_event.time)

        while self.simulator.event_priority_queue and self.simulator.event_priority_queue[0].time <= self.simulator.current_time:
            evt = heapq.heappop(self.simulator.event_priority_queue)
            if evt.event_type == 'JOB_ARRIVAL':
                job = evt.job
                if not self.simulator.cluster.fits_cluster_capacity(job):
                    job.status = "REJECTED"
                    self.simulator.rejected_jobs.append(job)
                else:
                    job.status = "WAITING"
                    self.simulator.waiting_queue.append(job)
            elif evt.event_type == 'JOB_COMPLETION':
                job = evt.job
                job.status = "COMPLETED"
                job.finish_time = self.simulator.current_time
                job.sla_violated = (job.finish_time > job.deadline)
                self.simulator.cluster.release(job)
                if job in self.simulator.running_jobs:
                    self.simulator.running_jobs.remove(job)
                self.simulator.completed_jobs.append(job)

        self.simulator.resource_utilization_history.append({
            "time": self.simulator.current_time,
            **self.simulator.cluster.to_dict()
        })
        return True

    def is_terminal(self) -> bool:
        if not self.simulator.event_priority_queue and not self.simulator.running_jobs and not self.simulator.waiting_queue:
            return True
        if (len(self.simulator.completed_jobs) + len(self.simulator.rejected_jobs)) >= len(self.original_jobs):
            return True
        return False

    def get_valid_action_mask(self) -> np.ndarray:
        """
        Valid-action mask over [0..max_action_slots-1, WAIT]:
        - Slot i is valid iff i < len(waiting_queue) and cluster.is_feasible(waiting_queue[i]).
        - WAIT (max_action_slots) is valid iff event_priority_queue is non-empty.
        """
        mask = np.zeros(self.max_action_slots + 1, dtype=bool)
        limit = min(self.max_action_slots, len(self.simulator.waiting_queue))
        for idx in range(limit):
            if self.simulator.cluster.is_feasible(self.simulator.waiting_queue[idx]):
                mask[idx] = True
        if len(self.simulator.event_priority_queue) > 0:
            mask[self.max_action_slots] = True
        return mask

    def reset(self) -> np.ndarray:
        self.simulator.reset()
        # Fast-forward simulation to first event timestamp
        if self.simulator.event_priority_queue and not self.simulator.waiting_queue:
            self._advance_next_event()
        return self._get_state()

    def _get_state(self) -> np.ndarray:
        if self.state_mode == "aggregate":
            cpu_u = self.simulator.cluster.cpu_utilization_pct / 100.0
            mem_u = self.simulator.cluster.memory_utilization_pct / 100.0
            gpu_u = self.simulator.cluster.gpu_utilization_pct / 100.0

            q_len = min(1.0, len(self.simulator.waiting_queue) / 50.0)

            if self.simulator.waiting_queue:
                avg_prio = sum(j.priority for j in self.simulator.waiting_queue) / (len(self.simulator.waiting_queue) * 5.0)
                avg_urgency = sum(max(0.1, j.deadline - self.simulator.current_time) for j in self.simulator.waiting_queue) / (len(self.simulator.waiting_queue) * 100.0)
            else:
                avg_prio = 0.5
                avg_urgency = 1.0

            return np.array([cpu_u, mem_u, gpu_u, q_len, avg_prio, min(1.0, avg_urgency)], dtype=np.float32)

        # Enhanced state: global cluster headroom + per-candidate job features
        c = self.simulator.cluster
        avail_cpu = c.available_cpu / max(1.0, float(c.total_cpu))
        avail_mem = c.available_memory_mb / max(1.0, float(c.total_memory_mb))
        avail_gpu = (c.available_gpu / float(c.total_gpu)) if c.total_gpu > 0 else 0.0
        q_len_norm = min(1.0, len(self.simulator.waiting_queue) / 25.0)
        has_events = 1.0 if len(self.simulator.event_priority_queue) > 0 else 0.0

        features: List[float] = [avail_cpu, avail_mem, avail_gpu, q_len_norm, has_events]
        for idx in range(self.max_action_slots):
            if idx < len(self.simulator.waiting_queue):
                j = self.simulator.waiting_queue[idx]
                feasible = 1.0 if c.is_feasible(j) else 0.0
                cpu_d = min(1.0, j.cpu_cores / max(1.0, float(c.total_cpu)))
                mem_d = min(1.0, j.memory_mb / max(1.0, float(c.total_memory_mb)))
                gpu_d = min(1.0, (j.gpu_units / float(c.total_gpu)) if c.total_gpu > 0 else 0.0)
                rt_norm = min(1.0, j.runtime / 120.0)
                prio_norm = j.priority / 5.0
                slack = j.deadline - (self.simulator.current_time + j.runtime)
                slack_norm = max(-1.0, min(1.0, slack / 100.0))
                features.extend([feasible, cpu_d, mem_d, gpu_d, rt_norm, prio_norm, slack_norm])
            else:
                features.extend([0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0])

        return np.array(features, dtype=np.float32)

    def step(self, action: int) -> Tuple[np.ndarray, float, bool, Dict[str, Any]]:
        """
        Executes action:
        0 to max_action_slots - 1 -> Schedule corresponding feasible job from waiting queue
        max_action_slots -> WAIT (advance simulation time to next event)
        """
        reward = 0.0
        invalid_action = False

        if action < 0 or action > self.max_action_slots:
            invalid_action = True
            reward = -5.0
        elif action < self.max_action_slots:
            if action < len(self.simulator.waiting_queue):
                candidate_job = self.simulator.waiting_queue[action]
                if self.simulator.cluster.is_feasible(candidate_job):
                    self.simulator.waiting_queue.remove(candidate_job)
                    candidate_job.status = "RUNNING"
                    candidate_job.start_time = self.simulator.current_time
                    candidate_job.waiting_time = round(candidate_job.start_time - candidate_job.arrival_time, 2)
                    candidate_job.assigned_server_id = int((hash(candidate_job.job_id) % 10) + 1)

                    self.simulator.cluster.allocate(candidate_job)
                    self.simulator.running_jobs.append(candidate_job)

                    finish_t = candidate_job.start_time + candidate_job.runtime
                    heapq.heappush(
                        self.simulator.event_priority_queue,
                        SimulationEvent(finish_t, 'JOB_COMPLETION', candidate_job)
                    )

                    self.simulator.execution_timeline.append({
                        "job_id": candidate_job.job_id,
                        "job_type": candidate_job.job_type,
                        "server_id": candidate_job.assigned_server_id,
                        "arrival_time": candidate_job.arrival_time,
                        "start_time": candidate_job.start_time,
                        "finish_time": finish_t,
                        "runtime": candidate_job.runtime,
                        "waiting_time": candidate_job.waiting_time,
                        "cpu": candidate_job.cpu_cores,
                        "memory_mb": candidate_job.memory_mb,
                        "gpu": candidate_job.gpu_units,
                        "sla_violated": (finish_t > candidate_job.deadline),
                        "priority": candidate_job.priority
                    })

                    util_bonus = (self.simulator.cluster.cpu_utilization_pct + self.simulator.cluster.memory_utilization_pct) / 100.0
                    wait_penalty = candidate_job.waiting_time / 50.0
                    sla_bonus = 2.0 if finish_t <= candidate_job.deadline else -5.0
                    reward = 5.0 + (util_bonus * 3.0) - wait_penalty + sla_bonus
                else:
                    invalid_action = True
                    reward = -5.0
            else:
                invalid_action = True
                reward = -5.0
        else:
            # WAIT action: valid only when pending events exist
            if self._advance_next_event():
                reward = -0.5
            else:
                invalid_action = True
                reward = -2.0

        done = self.is_terminal()
        next_state = self._get_state()
        return next_state, reward, done, {
            "completed_count": len(self.simulator.completed_jobs),
            "rejected_count": len(self.simulator.rejected_jobs),
            "invalid_action": invalid_action,
            "valid_action_mask": self.get_valid_action_mask().tolist(),
        }

def heapq_pop_event(sim: DiscreteEventSimulator):
    return heapq.heappop(sim.event_priority_queue)
