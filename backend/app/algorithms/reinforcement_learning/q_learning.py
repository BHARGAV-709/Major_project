import numpy as np
from typing import List, Dict, Any, Tuple, Optional, Union
from app.workload.job_model import Job
from app.simulation.resource_manager import ClusterResourceState
from app.algorithms.reinforcement_learning.environment import RLSchedulingEnv

class QLearningScheduler:
    """
    Tabular Q-Learning Scheduler for Resource Allocation.
    Supports both baseline 6D aggregate state ("aggregate") and compact
    per-candidate enhanced discrete state ("enhanced"), with consistent
    valid-action masking during exploration, exploitation, TD targets, and evaluation.
    """

    def __init__(self, 
                 episodes: int = 150, 
                 alpha: float = 0.1, 
                 gamma: float = 0.95, 
                 epsilon_start: float = 1.0, 
                 epsilon_min: float = 0.05, 
                 epsilon_decay: float = 0.97,
                 max_action_slots: int = 5,
                 state_mode: str = "aggregate",
                 use_action_masking: bool = True):
        if state_mode not in ("aggregate", "enhanced"):
            raise ValueError(f"Unsupported state_mode: {state_mode}")
        self.episodes = episodes
        self.alpha = alpha
        self.gamma = gamma
        self.epsilon = epsilon_start
        self.epsilon_min = epsilon_min
        self.epsilon_decay = epsilon_decay
        self.max_action_slots = max_action_slots
        self.state_mode = state_mode
        self.use_action_masking = use_action_masking
        self.num_actions = max_action_slots + 1  # 0..max_action_slots-1 = schedule job, max_action_slots = WAIT
        
        self.q_table: Dict[Tuple[int, ...], np.ndarray] = {}

    def _discretize_state(self, state: np.ndarray) -> Tuple[int, ...]:
        if self.state_mode == "aggregate":
            # Original 6D aggregate discretization: [cpu_u, mem_u, gpu_u, q_len, avg_prio, avg_urgency]
            bins = [
                int(np.digitize(state[0], bins=[0.3, 0.7, 0.9])),
                int(np.digitize(state[1], bins=[0.3, 0.7, 0.9])),
                int(np.digitize(state[2], bins=[0.3, 0.7, 0.9])),
                int(np.digitize(state[3], bins=[0.2, 0.5, 0.8])),
                int(np.digitize(state[4], bins=[0.4, 0.7])),
                int(np.digitize(state[5], bins=[0.3, 0.7]))
            ]
            return tuple(bins)

        # Enhanced discretization derived purely from 40D per-candidate state vector
        min_avail = float(min(state[0], state[1], state[2]))
        headroom_bin = int(np.digitize(min_avail, bins=[0.25, 0.6]))
        q_bin = int(np.digitize(float(state[3]), bins=[0.01, 0.10, 0.25]))
        has_events = int(state[4] > 0.5)

        best_slack_slot = -1
        best_slack_val = float("inf")
        shortest_slot = -1
        shortest_rt_val = float("inf")
        best_prio_slot = -1
        best_prio_val = float("-inf")

        for k in range(self.max_action_slots):
            off = 5 + 7 * k
            if state[off] > 0.5:  # feasible candidate
                rt_val = float(state[off + 4])
                prio_val = float(state[off + 5])
                slack_val = float(state[off + 6])
                if slack_val < best_slack_val:
                    best_slack_val = slack_val
                    best_slack_slot = k
                if rt_val < shortest_rt_val:
                    shortest_rt_val = rt_val
                    shortest_slot = k
                if prio_val > best_prio_val:
                    best_prio_val = prio_val
                    best_prio_slot = k

        urgent_flag = 1 if (best_slack_slot != -1 and best_slack_val < 0.15) else 0
        return (headroom_bin, q_bin, has_events, best_slack_slot, shortest_slot, best_prio_slot, urgent_flag)

    def _get_q_values(self, discrete_state: Tuple[int, ...]) -> np.ndarray:
        if discrete_state not in self.q_table:
            self.q_table[discrete_state] = np.zeros(self.num_actions, dtype=np.float32)
        return self.q_table[discrete_state]

    def select_action(self, state: np.ndarray, evaluate: bool = False, valid_mask: Optional[np.ndarray] = None) -> int:
        discrete_state = self._discretize_state(state)
        q_vals = self._get_q_values(discrete_state)

        if self.use_action_masking and valid_mask is not None:
            valid_indices = np.flatnonzero(valid_mask)
            if len(valid_indices) == 0:
                return self.max_action_slots
            if not evaluate and np.random.rand() < self.epsilon:
                return int(np.random.choice(valid_indices))
            masked_q = np.where(valid_mask, q_vals, -np.inf)
            return int(np.argmax(masked_q))

        if not evaluate and np.random.rand() < self.epsilon:
            return int(np.random.randint(0, self.num_actions))
        return int(np.argmax(q_vals))

    def evaluate_policy(
        self,
        jobs: List[Job],
        cluster_state: ClusterResourceState,
        max_steps: Optional[int] = None,
    ) -> Tuple[List[Job], float]:
        """
        Deterministic greedy evaluation of the learned policy (epsilon = 0).
        Never substitutes a training schedule for an incomplete test rollout.
        """
        step_limit = max_steps if max_steps is not None else max(500, 20 * len(jobs))
        eval_env = RLSchedulingEnv(
            jobs,
            cluster_state,
            self.max_action_slots,
            state_mode=self.state_mode,
            use_action_masking=self.use_action_masking,
        )
        state = eval_env.reset()
        done = eval_env.is_terminal()
        steps = 0
        total_reward = 0.0
        consecutive_infeasible = 0

        while not done and steps < step_limit:
            steps += 1
            valid_mask = eval_env.get_valid_action_mask() if self.use_action_masking else None
            if valid_mask is not None and not np.any(valid_mask):
                break
            action = self.select_action(state, evaluate=True, valid_mask=valid_mask)

            if not self.use_action_masking:
                if action < self.max_action_slots and action < len(eval_env.simulator.waiting_queue):
                    candidate_job = eval_env.simulator.waiting_queue[action]
                    if not eval_env.simulator.cluster.is_feasible(candidate_job):
                        consecutive_infeasible += 1
                        if consecutive_infeasible >= 3:
                            action = self.max_action_slots
                            consecutive_infeasible = 0
                    else:
                        consecutive_infeasible = 0
                else:
                    consecutive_infeasible = 0

            state, reward, done, _ = eval_env.step(action)
            total_reward += reward

        return eval_env.simulator.completed_jobs, float(total_reward)

    def train(
        self,
        jobs: Union[List[Job], List[List[Job]]],
        cluster_state: ClusterResourceState,
        max_steps: Optional[int] = None,
    ) -> Dict[str, Any]:
        workloads: List[List[Job]] = (
            jobs if (isinstance(jobs, list) and len(jobs) > 0 and isinstance(jobs[0], list)) else [jobs]  # type: ignore[list-item]
        )
        envs = [
            RLSchedulingEnv(
                w,
                cluster_state,
                self.max_action_slots,
                state_mode=self.state_mode,
                use_action_masking=self.use_action_masking,
            )
            for w in workloads
        ]
        max_jobs = max((len(w) for w in workloads), default=0)
        step_limit = max_steps if max_steps is not None else max(500, 20 * max_jobs)
        history = []

        for ep in range(1, self.episodes + 1):
            env = envs[(ep - 1) % len(envs)]
            state = env.reset()
            total_reward = 0.0
            done = env.is_terminal()
            step_count = 0

            while not done and step_count < step_limit:
                step_count += 1
                disc_state = self._discretize_state(state)
                valid_mask = env.get_valid_action_mask() if self.use_action_masking else None
                if valid_mask is not None and not np.any(valid_mask):
                    break
                action = self.select_action(state, evaluate=False, valid_mask=valid_mask)

                next_state, reward, done, _ = env.step(action)
                next_disc_state = self._discretize_state(next_state)

                q_current = self._get_q_values(disc_state)[action]
                if done:
                    q_next_max = 0.0
                else:
                    next_q = self._get_q_values(next_disc_state)
                    if self.use_action_masking:
                        next_mask = env.get_valid_action_mask()
                        q_next_max = float(np.max(np.where(next_mask, next_q, -np.inf))) if np.any(next_mask) else 0.0
                    else:
                        q_next_max = float(np.max(next_q))

                td_target = reward + (self.gamma * q_next_max if not done else 0.0)
                self._get_q_values(disc_state)[action] += self.alpha * (td_target - q_current)

                state = next_state
                total_reward += reward

            self.epsilon = max(self.epsilon_min, self.epsilon * self.epsilon_decay)

            completed = env.simulator.completed_jobs
            history.append({
                "episode": ep,
                "workload_idx": (ep - 1) % len(envs),
                "steps": step_count,
                "reward": round(float(total_reward), 2),
                "epsilon": round(float(self.epsilon), 3),
                "completed": len(completed),
                "rejected": len(env.simulator.rejected_jobs),
            })

        # Evaluate learned greedy policy without ever falling back to training episodes
        eval_completed, eval_reward = self.evaluate_policy(workloads[0], cluster_state, max_steps=max_steps)

        return {
            "history": history,
            "best_completed_jobs": eval_completed,
            "eval_reward": round(float(eval_reward), 2),
            "q_table_size": len(self.q_table),
        }
